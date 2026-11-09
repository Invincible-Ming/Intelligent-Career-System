"""PostgreSQL-backed subscription indexing queue with bounded, restartable workers."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import weakref
from datetime import UTC, datetime

import anyio
from sqlalchemy import case, exists, func, or_, select
from sqlalchemy.dialects.postgresql import insert

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.limits import BudgetExceeded, InvocationBudget, invocation_budget, operation_actor_is_admin
from app.core.models import (
    Document,
    DocumentJob,
    DocumentParse,
    DocumentSearchIndex,
    User,
    UserKnowledgePreference,
    UserSubscription,
)
from app.services.bailian import bailian_service
from app.services.bm25_service import bm25_service
from app.services.credits import InsufficientCredits, billing_scope
from app.services.document_access import public_document_clause
from app.services.knowledge_policy import PAID_PLANS
from app.services.milvus_service import milvus_service

logger = logging.getLogger(__name__)
PUBLIC_BM25_SCOPE = '__public_knowledge__'


class KnowledgeIndexUnavailable(RuntimeError):
    """Actionable index state without model errors or document contents."""


def eligible_account():
    if settings.KNOWLEDGE_PROVIDER == "milvus":
        return User.is_active.is_(True)
    if settings.KNOWLEDGE_PROVIDER == "credits":
        selected = exists(select(UserKnowledgePreference.user_id).where(
            UserKnowledgePreference.user_id == User.id, UserKnowledgePreference.provider == "milvus",
        ))
        return User.is_active.is_(True) & selected
    subscribed = exists(select(UserSubscription.user_id).where(
        UserSubscription.user_id == User.id, UserSubscription.plan.in_(PAID_PLANS),
        UserSubscription.expires_at > func.now(),
    ))
    return User.is_active.is_(True) & subscribed


class KnowledgeIndexService:
    def __init__(self):
        self._bm25_versions = {}
        self._bm25_locks = weakref.WeakValueDictionary()

    def signature(self):
        from app.services.local_models import embedding_identity
        # Immutable document IDs identify the persisted chunks. Model/collection changes invalidate indexes.
        config = ["subscription-index-v1", *embedding_identity(),
                  settings.EMBEDDING_DIMENSION, milvus_service.collection]
        return hashlib.sha256(json.dumps(config).encode()).hexdigest()

    async def enqueue_owner(self, session, owner_id, *, retry_failed=False, document_id=None):
        if settings.KNOWLEDGE_PROVIDER not in ("milvus", "subscription", "credits"):
            return 0
        signature = self.signature()
        conditions = [DocumentSearchIndex.document_id.is_(None), DocumentSearchIndex.signature != signature]
        if retry_failed:
            conditions.append(DocumentSearchIndex.status == "failed")
        scope = [Document.owner_id == owner_id, Document.status == "ready"]
        if document_id is not None:
            scope.append(Document.id == document_id)
        ids = (await session.execute(select(Document.id).outerjoin(
            DocumentSearchIndex, DocumentSearchIndex.document_id == Document.id,
        ).where(*scope, or_(*conditions)))).scalars().all()
        if ids:
            stmt = insert(DocumentSearchIndex).values([
                {"document_id": identifier, "signature": signature, "status": "pending"} for identifier in ids
            ])
            await session.execute(stmt.on_conflict_do_update(
                index_elements=[DocumentSearchIndex.document_id],
                set_={"signature": signature, "status": "pending", "error_message": None,
                      "updated_at": datetime.now(UTC)},
            ))
        if settings.DOCUMENT_QUEUE_ENABLED:
            from app.services.document_jobs import enqueue_job
            pending = (await session.execute(select(DocumentSearchIndex.document_id).join(
                Document, Document.id == DocumentSearchIndex.document_id,
            ).where(*scope, DocumentSearchIndex.status == "pending"))).scalars().all()
            for identifier in pending:
                job = await session.get(DocumentJob, (identifier, "index"))
                # Only an explicit retry or a newly invalidated index may reset
                # an exhausted job. Periodic reconciliation must preserve its cap.
                if (job is None or job.status == "completed" or job.fingerprint != signature
                        or (job.status == "failed" and (retry_failed or identifier in ids))):
                    await enqueue_job(session, identifier, "index", fingerprint=signature, reset=True)
                    document = await session.get(Document, identifier)
                    document.processing_stage, document.error_message = "indexing", None
                elif job.status == "failed":
                    # Repair legacy pending index rows without granting another run.
                    state = await session.get(DocumentSearchIndex, identifier)
                    state.status = "failed"
                    state.error_message = state.error_message or "索引任务已失败，请手动重试。"
                    document = await session.get(Document, identifier)
                    document.processing_stage = "failed"
                    document.error_message = document.error_message or state.error_message
        return len(ids)

    async def enqueue_active(self):
        async with AsyncSessionLocal() as session:
            owners = (await session.execute(select(User.id).where(eligible_account()))).scalars().all()
            for owner in owners:
                await self.enqueue_owner(session, owner)
            await session.commit()

    async def status(self, session, owner_id, document_type=None):
        # Aggregate in PostgreSQL: no per-document rows or repeated signature hashing.
        signature = self.signature()
        ready = (DocumentSearchIndex.signature == signature) & (DocumentSearchIndex.status == "ready")
        failed = (DocumentSearchIndex.signature == signature) & (DocumentSearchIndex.status == "failed")
        stmt = select(func.count(Document.id).label("total"),
                      func.sum(case((ready, 1), else_=0)).label("ready"),
                      func.sum(case((failed, 1), else_=0)).label("failed")).select_from(Document).outerjoin(
            DocumentSearchIndex, DocumentSearchIndex.document_id == Document.id,
        ).where(Document.owner_id == owner_id, Document.status == "ready")
        if document_type is not None:
            stmt = stmt.where(Document.document_type == document_type)
        row = (await session.execute(stmt)).one()
        total, ready_count, failed_count = (int(value or 0) for value in row)
        return {"total": total, "ready": ready_count, "pending": total - ready_count - failed_count,
                "failed": failed_count}

    def _owner_lock(self, owner_id):
        # A waiter/holder retains its lock; unused users do not leave permanent locks.
        key = str(owner_id)
        lock = self._bm25_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._bm25_locks[key] = lock
        return lock

    async def prepare_search(self, session, owner_id, document_type=None, *, require_complete=False):
        from app.services.retrieval_trace import retrieval_stage
        async with retrieval_stage('index'):
            return await self._prepare_search(session, owner_id, document_type, require_complete=require_complete)

    async def _require_complete_indexes(self, session, owner_id, document_type):
        status = await self.status(session, owner_id, document_type)
        if status["pending"]:
            raise KnowledgeIndexUnavailable("正在准备文件检索，请在知识库页面查看进度，完成后重试。")
        if status["failed"]:
            raise KnowledgeIndexUnavailable("部分文件索引建立失败，请在知识库页面重试，或联系管理员检查模型额度与检索服务。")

    async def _prepare_search(self, session, owner_id, document_type=None, *, require_complete=False):
        if require_complete:
            # Evaluation must not silently assess only a subset of its corpus.
            await self._require_complete_indexes(session, owner_id, document_type)
        signature = self.signature()
        rows = (await session.execute(select(Document.id, Document.document_type, DocumentSearchIndex.updated_at).join(
            DocumentSearchIndex, DocumentSearchIndex.document_id == Document.id,
        ).where(
            Document.owner_id == owner_id, Document.status == "ready", DocumentSearchIndex.status == "ready",
            DocumentSearchIndex.signature == signature,
        ))).all()
        published = (await session.execute(select(
            Document.id, Document.document_type, DocumentSearchIndex.updated_at,
        ).join(DocumentSearchIndex, DocumentSearchIndex.document_id == Document.id).where(
            public_document_clause(), DocumentSearchIndex.status == 'ready',
            DocumentSearchIndex.signature == signature,
        ))).all()
        allowed_ids = list(dict.fromkeys(str(identifier) for identifier, kind, _ in [*rows, *published]
                                        if document_type is None or kind == document_type))
        if not allowed_ids:
            # Public ready files count too. An unready private file cannot block
            # them, but a wholly unready requested scope is still an availability
            # error, not a claim that its contents have no matching passages.
            if not require_complete:
                await self._require_complete_indexes(session, owner_id, document_type)
        public_ids = {identifier for identifier, _, _ in published}
        # Shared text is materialized once per process, never copied per user.
        public_version = tuple(sorted((str(identifier), updated.isoformat()) for identifier, _, updated in published))
        async with self._owner_lock(PUBLIC_BM25_SCOPE):
            if self._bm25_versions.get(PUBLIC_BM25_SCOPE) != public_version:
                contents = (await session.execute(select(
                    Document.id, Document.document_type, DocumentParse.chunks,
                ).join(DocumentParse, DocumentParse.document_id == Document.id).where(
                    Document.id.in_(public_ids), public_document_clause(),
                ))).all() if public_ids else []
                if public_ids or PUBLIC_BM25_SCOPE in self._bm25_versions:
                    await bm25_service.replace_owner(PUBLIC_BM25_SCOPE, [
                        {'document_id': str(identifier), 'document_type': kind,
                         'chunks': [chunk['content'] for chunk in chunks]} for identifier, kind, chunks in contents
                    ])
                self._bm25_versions[PUBLIC_BM25_SCOPE] = public_version
        rows = [row for row in rows if row[0] not in public_ids]
        # Every backend process materializes each private owner partition separately.
        version = tuple(sorted((str(identifier), updated.isoformat()) for identifier, _, updated in rows))
        async with self._owner_lock(owner_id):
            if self._bm25_versions.get(str(owner_id)) != version:
                # Only load chunk bodies when the lightweight index version actually changed.
                ids = [identifier for identifier, _, _ in rows]
                contents = (await session.execute(select(
                    Document.id, Document.document_type, DocumentParse.chunks,
                ).join(DocumentParse, DocumentParse.document_id == Document.id).where(
                    Document.owner_id == owner_id, Document.id.in_(ids), Document.status == "ready",
                ))).all() if ids else []
                await bm25_service.replace_owner(str(owner_id), [
                    {"document_id": str(identifier), "document_type": kind,
                     "chunks": [chunk["content"] for chunk in chunks]} for identifier, kind, chunks in contents
                ])
                self._bm25_versions[str(owner_id)] = version
        return allowed_ids

    async def process_one(self, document_id=None, before_commit=None):
        async with AsyncSessionLocal() as session:
            # Locks are held through the bounded job. A crash rolls back to pending; another worker skips it meanwhile.
            query = select(Document, DocumentParse, DocumentSearchIndex).join(
                DocumentParse, DocumentParse.document_id == Document.id,
            ).join(DocumentSearchIndex, DocumentSearchIndex.document_id == Document.id).join(
                User, User.id == Document.owner_id,
            ).where(eligible_account(), Document.status == "ready",
                    DocumentSearchIndex.status.in_(("pending", "failed") if document_id else ("pending",)),
                    DocumentSearchIndex.signature == self.signature())
            if document_id is not None:
                query = query.where(Document.id == document_id)
            row = (await session.execute(query.order_by(Document.created_at).limit(1)
                .with_for_update(of=(DocumentSearchIndex, Document), skip_locked=True))).first()
            if row is None:
                return False
            document, parsed, state = row
            token = invocation_budget.set(InvocationBudget(
                time.monotonic() + settings.KNOWLEDGE_INDEX_TIMEOUT, settings.KNOWLEDGE_INDEX_MAX_CALLS,
            ))
            actor_token = operation_actor_is_admin.set(False)
            failure = None
            try:
                with billing_scope(document.owner_id, "knowledge_index"), anyio.fail_after(settings.KNOWLEDGE_INDEX_TIMEOUT):
                    await milvus_service.initialize()
                    chunks = [chunk["content"] for chunk in parsed.chunks]
                    if not chunks or not all(isinstance(chunk, str) and chunk.strip() for chunk in chunks):
                        raise ValueError("missing chunks")
                    vectors = []
                    for start in range(0, len(chunks), 10):
                        vectors.extend(await bailian_service.embed(chunks[start:start + 10]))
                    # Retried/crashed jobs replace only this document, so duplicate vectors cannot accumulate.
                    await milvus_service.delete_document(str(document.id))
                    await milvus_service.insert(document_id=str(document.id), owner_id=str(document.owner_id),
                                                document_type=document.document_type, chunks=chunks, vectors=vectors)
                    if before_commit:
                        await before_commit(session)
                    state.status = "ready"
                    state.error_message = None
                    from app.services.document_publication import publish_if_requested
                    await publish_if_requested(session, document, self.signature())
            except (Exception, BudgetExceeded, InsufficientCredits) as exc:
                failure = exc
                state.status = "failed"
                state.error_message = (str(exc) if isinstance(exc, InsufficientCredits) else
                                       "文件索引建立失败，请检查 Embedding 额度和向量服务后重试。")
                logger.warning("文件索引任务失败（%s），document_id=%s", type(exc).__name__, document.id)
            finally:
                invocation_budget.reset(token)
                operation_actor_is_admin.reset(actor_token)
            state.updated_at = datetime.now(UTC)
            await session.commit()
            if document_id is not None and failure is not None:
                # Let RabbitMQ's durable execution policy decide whether/when to retry.
                raise failure
            return True

    async def run(self):
        while True:
            try:
                await self.enqueue_active()
                if await self.process_one():
                    continue
            except Exception as exc:
                logger.warning("文件索引队列暂不可用（%s），稍后重试", type(exc).__name__)
            await asyncio.sleep(5)


knowledge_index_service = KnowledgeIndexService()
