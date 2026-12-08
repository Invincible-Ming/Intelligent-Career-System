"""PostgreSQL outbox -> durable RabbitMQ -> leased, idempotent document workers."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from datetime import timedelta

import aio_pika
from sqlalchemy import func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.limits import BudgetExceeded, InvocationBudget, invocation_budget, operation_actor_is_admin
from app.core.models import Document, DocumentJob, DocumentSearchIndex, User
from app.services.credits import InsufficientCredits, billing_scope

logger = logging.getLogger(__name__)


async def database_now(session):
    # Worker/VM clocks can differ. All leases and delivery deadlines use PostgreSQL time.
    return (await session.execute(select(func.clock_timestamp()))).scalar_one()


async def enqueue_job(session, document_id, kind, *, fingerprint=None, reset=False):
    values = dict(document_id=document_id, kind=kind, fingerprint=fingerprint,
                  generation=1, status="pending", attempts=0, next_attempt_at=func.now())
    statement = insert(DocumentJob).values(**values)
    if reset:
        statement = statement.on_conflict_do_update(index_elements=["document_id", "kind"], set_={
            **{key: value for key, value in values.items() if key not in ("document_id", "kind", "generation")},
            "generation": DocumentJob.generation + 1, "lease_token": None, "lease_until": None,
            "published_at": None,
            "dispatch_token": None, "dispatch_until": None,
        })
    else:
        statement = statement.on_conflict_do_nothing(index_elements=["document_id", "kind"])
    await session.execute(statement)


def worker_concurrency(kind):
    if kind not in ("parse", "index"):
        raise ValueError("未知文档任务类型")
    return settings.DOCUMENT_PARSE_CONCURRENCY if kind == "parse" else settings.DOCUMENT_INDEX_CONCURRENCY


class DocumentBroker:
    def __init__(self):
        self.connection = None
        self.channels, self.queues = {}, {}
        self.lock = asyncio.Lock()

    async def connect(self, kind="parse"):
        concurrency = worker_concurrency(kind)
        if not settings.RABBITMQ_URL:
            raise RuntimeError("请运行 setup_rabbitmq.py 或配置 RABBITMQ_URL")
        async with self.lock:
            channel = self.channels.get(kind)
            if channel is not None and not channel.is_closed:
                return self.queues[kind]
            if self.connection is None or self.connection.is_closed:
                self.connection = await aio_pika.connect_robust(settings.RABBITMQ_URL, timeout=4,
                                                               reconnect_interval=2, fail_fast=True)
            channel = await self.connection.channel(publisher_confirms=True, on_return_raises=True)
            try:
                await channel.set_qos(prefetch_count=concurrency)
                name = settings.DOCUMENT_QUEUE_NAME + "." + kind
                dead = await channel.declare_queue(name + ".dead", durable=True)
                queue = await channel.declare_queue(name, durable=True, arguments={
                    "x-dead-letter-exchange": "", "x-dead-letter-routing-key": dead.name,
                })
            except BaseException:
                await channel.close()
                raise
            self.channels[kind], self.queues[kind] = channel, queue
            return queue

    async def publish(self, payload):
        kind = payload["kind"]
        queue = await self.connect(kind)
        await self.channels[kind].default_exchange.publish(aio_pika.Message(
            json.dumps(payload).encode(), delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            content_type="application/json", message_id=f"{payload['document_id']}:{kind}:{payload['generation']}",
        ), routing_key=queue.name, mandatory=True, timeout=5)

    async def close(self):
        if self.connection is not None:
            await self.connection.close()
        self.connection = None
        self.channels.clear()
        self.queues.clear()


class DocumentJobs:
    def __init__(self):
        self.broker = DocumentBroker()

    async def recover_expired(self):
        async with AsyncSessionLocal() as session:
            expired = (await session.execute(select(DocumentJob).where(
                DocumentJob.status == "running", DocumentJob.lease_until < func.now(),
            ).with_for_update(skip_locked=True).limit(50))).scalars().all()
            for job in expired:
                # Indexing owns the document lock until its bounded transaction ends.
                # Never wait for it while holding the job lock (heartbeat needs that lock).
                document = (await session.execute(select(Document).where(Document.id == job.document_id)
                    .with_for_update(skip_locked=True))).scalar_one_or_none()
                if document is None:
                    continue
                job.lease_token = job.lease_until = None
                job.status = "failed" if job.attempts >= settings.DOCUMENT_JOB_MAX_ATTEMPTS else "pending"
                job.next_attempt_at = await database_now(session)
                if document:
                    document.processing_stage = "failed" if job.status == "failed" else "queued"
                    if job.kind == "parse":
                        document.status = "failed" if job.status == "failed" else "processing"
                    if job.status == "failed":
                        document.error_message = "后台处理多次中断，请重试。"
                        if job.kind == "index":
                            index = await session.get(DocumentSearchIndex, job.document_id)
                            if index is not None:
                                index.status, index.error_message = "failed", document.error_message
            await session.commit()
            return len(expired)

    async def dispatch_once(self):
        await self.recover_expired()
        # Reserve under short row locks. Never hold a DB transaction open while
        # connecting to RabbitMQ or waiting for publisher confirms.
        async with AsyncSessionLocal() as session:
            jobs = (await session.execute(select(DocumentJob).where(
                DocumentJob.next_attempt_at <= func.now(),
                or_(DocumentJob.dispatch_until.is_(None), DocumentJob.dispatch_until <= func.now()),
                or_(DocumentJob.status == "pending", (DocumentJob.status == "published") & (
                    DocumentJob.published_at < func.now() - timedelta(seconds=settings.DOCUMENT_JOB_REPUBLISH_SECONDS))),
            ).order_by(DocumentJob.next_attempt_at).with_for_update(skip_locked=True).limit(16))).scalars().all()
            reserved = []
            now = await database_now(session)
            for job in jobs:
                job.dispatch_token = uuid.uuid4()
                # Four waves of bounded 10s publishes fit inside this lease.
                job.dispatch_until = now + timedelta(seconds=60)
                reserved.append((job.document_id, job.kind, job.generation, job.dispatch_token))
            await session.commit()
        gate = asyncio.Semaphore(4)

        async def publish(reservation):
            identifier, kind, generation, token = reservation
            async with gate:
                confirmed = False
                try:
                    async with asyncio.timeout(10):
                        await self.broker.publish({"document_id": str(identifier), "kind": kind,
                                                   "generation": generation})
                    confirmed = True
                except Exception as exc:
                    logger.warning("文档消息投递失败，将自动重试（%s）", type(exc).__name__)
                async with AsyncSessionLocal() as session:
                    await session.execute(text("SET LOCAL lock_timeout = '2s'"))
                    values = {"dispatch_token": None, "dispatch_until": None}
                    if confirmed:
                        values.update(status="published", published_at=func.clock_timestamp())
                    else:
                        values["next_attempt_at"] = func.clock_timestamp() + timedelta(
                            seconds=settings.DOCUMENT_JOB_RETRY_SECONDS)
                    # Consumers may already have claimed/finished/deferred the
                    # message, or a reset may have replaced this generation.
                    await session.execute(update(DocumentJob).where(
                        DocumentJob.document_id == identifier, DocumentJob.kind == kind,
                        DocumentJob.generation == generation, DocumentJob.dispatch_token == token,
                        DocumentJob.dispatch_until > func.clock_timestamp(),
                        DocumentJob.status.in_(("pending", "published")),
                    ).values(**values))
                    await session.commit()
                return int(confirmed)

        tasks = [asyncio.create_task(publish(item)) for item in reserved]
        try:
            return sum(await asyncio.gather(*tasks))
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def dispatch_loop(self):
        while True:
            try:
                await self.dispatch_once()
            except Exception as exc:
                logger.warning("文档队列暂不可用，待投递任务已保存在数据库（%s）", type(exc).__name__)
            await asyncio.sleep(settings.DOCUMENT_JOB_POLL_SECONDS)

    async def reconcile_loop(self):
        """Backend-only maintenance, independent of all RabbitMQ publishers."""
        from app.services.knowledge_index import knowledge_index_service
        while True:
            try:
                await knowledge_index_service.enqueue_active()
            except Exception as exc:
                logger.warning("索引补建暂不可用，稍后重试（%s）", type(exc).__name__)
            await asyncio.sleep(max(5, settings.DOCUMENT_JOB_POLL_SECONDS))

    async def claim(self, identifier, kind, generation):
        async with AsyncSessionLocal() as session:
            # A short concurrent reset/claim can own the row. Never ACK merely
            # because it is locked; timeout propagates for NACK/requeue.
            await session.execute(text("SET LOCAL lock_timeout = '5s'"))
            if kind not in ("parse", "index"):
                raise ValueError("未知文档任务类型")
            await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
                                  {"key": "document-admission:" + kind})
            job = (await session.execute(select(DocumentJob).where(
                DocumentJob.document_id == identifier, DocumentJob.kind == kind,
            ).with_for_update())).scalar_one_or_none()
            current = await database_now(session)
            if (job is None or job.generation != generation or job.status not in ("pending", "published")
                    or job.next_attempt_at > current):
                return None
            job.dispatch_token = job.dispatch_until = None
            owner = await session.scalar(select(Document.owner_id).where(Document.id == identifier))
            await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
                                  {"key": "document-owner-admission:" + str(owner)})
            running = (DocumentJob.status == "running", DocumentJob.lease_until > current)
            total = await session.scalar(select(func.count()).select_from(DocumentJob).where(
                *running, DocumentJob.kind == kind))
            own = await session.scalar(select(func.count()).select_from(DocumentJob).join(
                Document, Document.id == DocumentJob.document_id).where(*running, Document.owner_id == owner))
            limit = settings.DOCUMENT_PARSE_MAX_ACTIVE if kind == "parse" else settings.DOCUMENT_INDEX_MAX_ACTIVE
            if total >= limit or own >= settings.DOCUMENT_MAX_ACTIVE_PER_USER:
                # ACK only after deferral commits. The outbox republishes later;
                # waiting for capacity never burns a processing attempt.
                job.status, job.published_at = "pending", None
                job.next_attempt_at = current + timedelta(seconds=settings.DOCUMENT_JOB_POLL_SECONDS)
                await session.commit()
                return None
            token = uuid.uuid4()
            job.status, job.lease_token = "running", token
            job.lease_until = current + timedelta(seconds=settings.DOCUMENT_JOB_LEASE_SECONDS)
            job.attempts += 1
            await session.commit()
            return token

    async def guard(self, session, identifier, kind, generation, token):
        from app.services.document_service import DocumentLeaseLost
        job = (await session.execute(select(DocumentJob).where(
            DocumentJob.document_id == identifier, DocumentJob.kind == kind,
        ).with_for_update())).scalar_one_or_none()
        if (job is None or job.status != "running" or job.generation != generation or job.lease_token != token
                or job.lease_until <= await database_now(session)):
            raise DocumentLeaseLost("任务执行资格已失效")
        return job

    async def progress(self, identifier, kind, generation, token, stage=None):
        async with AsyncSessionLocal() as session:
            job = await self.guard(session, identifier, kind, generation, token)
            job.lease_until = await database_now(session) + timedelta(seconds=settings.DOCUMENT_JOB_LEASE_SECONDS)
            notify_owner = None
            if stage:
                document = await session.get(Document, identifier)
                if document:
                    document.processing_stage = stage
                    document.processing_attempts = job.attempts
                    notify_owner = document.owner_id
            await session.commit()
        if notify_owner is not None:
            from app.services.task_events import publish_document_event

            await publish_document_event(notify_owner, identifier, stage)

    async def heartbeat(self, identifier, kind, generation, token, task):
        while True:
            await asyncio.sleep(settings.DOCUMENT_JOB_LEASE_SECONDS / 3)
            try:
                await self.progress(identifier, kind, generation, token)
            except Exception:
                task.cancel()  # Stop spending resources if the lease cannot be maintained.
                return

    async def finish(self, identifier, kind, generation, token, error=None):
        async with AsyncSessionLocal() as session:
            job = await self.guard(session, identifier, kind, generation, token)
            from app.services.bailian import OcrServiceError
            from app.services.credits import InsufficientCredits
            from app.services.sandbox_client import SandboxBusy
            if isinstance(error, SandboxBusy):
                job.status, job.lease_token, job.lease_until = "pending", None, None
                job.attempts = max(0, job.attempts - 1)
                job.next_attempt_at = await database_now(session) + timedelta(seconds=settings.DOCUMENT_JOB_RETRY_SECONDS)
                document = await session.get(Document, identifier)
                if document is not None:
                    document.status, document.processing_stage = "processing", "queued"
                    document.error_message = "解析资源繁忙，等待后台空位"
                    document.processing_attempts = job.attempts
                await session.commit()
                return
            permanent = isinstance(error, (ValueError, InsufficientCredits, PermissionError, OcrServiceError))
            retry = error is not None and not permanent and job.attempts < settings.DOCUMENT_JOB_MAX_ATTEMPTS
            job.status = "pending" if retry else "failed" if error else "completed"
            job.next_attempt_at = await database_now(session) + timedelta(seconds=settings.DOCUMENT_JOB_RETRY_SECONDS * 2 ** (job.attempts - 1))
            job.lease_token = job.lease_until = None
            notify_owner = None
            notify_stage = None
            document = await session.get(Document, identifier)
            if document:
                if error:
                    if kind == "parse":
                        document.status = "processing" if retry else "failed"
                    document.processing_stage = "retrying" if retry else "failed"
                    document.error_message = (str(error) if permanent else "后台处理暂时失败，稍后自动重试。" if retry
                                              else "后台处理失败，请重试或联系管理员。")[:500]
                    if kind == "index" and not retry:
                        index = await session.get(DocumentSearchIndex, identifier)
                        if index is not None:
                            index.status, index.error_message = "failed", document.error_message
                elif kind == "index" or document.processing_stage != "indexing":
                    document.processing_stage = "completed"
                    document.error_message = None
                notify_owner = document.owner_id
                notify_stage = document.processing_stage
            await session.commit()
        if notify_owner is not None:
            from app.services.task_events import publish_document_event

            await publish_document_event(notify_owner, identifier, notify_stage or "")

    async def execute(self, identifier, kind, generation, token):
        from app.services.document_service import DocumentLeaseLost, document_service
        from app.services.knowledge_index import knowledge_index_service
        from app.services.minio_service import minio_service
        timeout = settings.UPLOAD_TOTAL_TIMEOUT if kind == "parse" else settings.KNOWLEDGE_INDEX_TIMEOUT
        budget_token = invocation_budget.set(InvocationBudget(time.monotonic() + timeout, settings.MAX_MODEL_CALLS_PER_OPERATION))
        actor_token = operation_actor_is_admin.set(False)
        beat = asyncio.create_task(self.heartbeat(identifier, kind, generation, token, asyncio.current_task()))
        try:
            async with asyncio.timeout(timeout), AsyncSessionLocal() as session:
                document = await session.get(Document, identifier)
                user = await session.get(User, document.owner_id) if document else None
                if document is None or user is None or not user.is_active:
                    raise PermissionError("账号已停用或文档不存在")
                with billing_scope(user.id, "document_" + kind, execution_id="document:" + str(identifier)):
                    if kind == "parse":
                        await self.progress(identifier, kind, generation, token, "parsing")
                        data = await minio_service.download(document.minio_object_key)
                        if not data or len(data) > settings.max_upload_size_bytes:
                            raise ValueError("原文件为空或超过大小限制，请重新上传")

                        async def progress(stage):
                            await self.progress(identifier, kind, generation, token, stage)

                        async def fence(writer):
                            await self.complete_in_transaction(writer, identifier, kind, generation, token)

                        await document_service._process_document(session=session, document=document, data=data,
                                                                 progress=progress, before_commit=fence)
                        return  # Parse result and completed receipt were committed atomically.
                    else:
                        await self.progress(identifier, kind, generation, token, "indexing")
                        from app.services.knowledge_service import knowledge_service
                        if await knowledge_service.provider(session, user.id) != "milvus":
                            # The user can switch retrieval providers while a job is waiting.
                            await self.finish(identifier, kind, generation, token)
                            return
                        async def fence_index(writer):
                            await self.complete_in_transaction(writer, identifier, kind, generation, token)

                        processed = await knowledge_index_service.process_one(document_id=identifier, before_commit=fence_index)
                        # The index processor owns its DB transaction and excludes duplicate work via row locks.
                        async with AsyncSessionLocal() as check:
                            state = await check.get(DocumentSearchIndex, identifier)
                            if state is None or state.status != "ready":
                                raise RuntimeError("索引尚未完成")
                        if processed:
                            return  # Index state and completed receipt share the same commit.
            await self.finish(identifier, kind, generation, token)
        except DocumentLeaseLost:
            pass
        except asyncio.CancelledError:
            # Leave an unacked delivery and durable running lease for recovery after a crash/cancel.
            raise
        except (Exception, BudgetExceeded, InsufficientCredits) as exc:
            logger.warning("文档后台任务失败 kind=%s document_id=%s error=%s", kind, identifier, type(exc).__name__)
            with contextlib.suppress(DocumentLeaseLost):
                await self.finish(identifier, kind, generation, token, exc)
        finally:
            beat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await beat
            invocation_budget.reset(budget_token)
            operation_actor_is_admin.reset(actor_token)

    async def complete_in_transaction(self, session, identifier, kind, generation, token):
        """Commit result and execution receipt together, closing the crash-before-ack window."""
        job = await self.guard(session, identifier, kind, generation, token)
        job.status, job.lease_token, job.lease_until = "completed", None, None
        if kind == "index":
            document = await session.get(Document, identifier)
            document.processing_stage, document.error_message = "completed", None

    async def consume(self, message, *, expected_kind=None):
        try:
            if len(message.body) > 512:
                raise ValueError()
            payload = json.loads(message.body)
            if (not isinstance(payload, dict) or set(payload) != {"document_id", "kind", "generation"}
                    or type(payload["document_id"]) is not str or payload["kind"] not in ("parse", "index")):
                raise ValueError()
            if expected_kind is not None and payload["kind"] != expected_kind:
                raise ValueError()
            identifier = uuid.UUID(payload["document_id"])
            generation = payload["generation"]
            if type(generation) is not int or generation < 1:
                raise ValueError()
        except (ValueError, TypeError, KeyError):
            await message.reject(requeue=False)
            return
        try:
            token = await self.claim(identifier, payload["kind"], generation)
            if token is not None:
                await self.execute(identifier, payload["kind"], generation, token)
            await message.ack()  # DB result/retry state is committed before acknowledging delivery.
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await message.nack(requeue=True)
            raise
        except Exception as exc:
            logger.warning("文档消息处理暂不可用（%s），保留消息", type(exc).__name__)
            await message.nack(requeue=True)
            await asyncio.sleep(1)


document_jobs = DocumentJobs()
