"""Durable cleanup after the document and its access scope were atomically removed.

Polling a PostgreSQL outbox keeps deletion independent of RabbitMQ availability.
Every storage operation is idempotent and uses the original document/object ID.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from contextlib import asynccontextmanager, suppress
from datetime import timedelta

from sqlalchemy import and_, func, or_, select, text

from app.core.database import AsyncSessionLocal
from app.core.models import DocumentDeletion
from app.services.bm25_service import bm25_service
from app.services.milvus_service import milvus_service
from app.services.minio_service import minio_service

logger = logging.getLogger(__name__)
LEASE_SECONDS = 60
TASK_TIMEOUT = 40
POLL_SECONDS = 2


class CleanupLeaseLost(Exception):
    pass


class DocumentDeletions:
    def __init__(self, factory=None):
        self.factory = factory

    @asynccontextmanager
    async def transaction(self):
        async with asyncio.timeout(5), (self.factory or AsyncSessionLocal)() as session:
            await session.execute(text("SET LOCAL lock_timeout = '2s'"))
            yield session
            await session.commit()

    async def claim(self):
        claimed = []
        async with self.transaction() as session:
            rows = (await session.scalars(select(DocumentDeletion).where(or_(
                and_(DocumentDeletion.status == "pending", DocumentDeletion.next_attempt_at <= func.clock_timestamp()),
                and_(DocumentDeletion.status == "running", DocumentDeletion.lease_until <= func.clock_timestamp()),
            )).order_by(DocumentDeletion.next_attempt_at, DocumentDeletion.created_at)
                .with_for_update(skip_locked=True).limit(2))).all()
            now = await session.scalar(select(func.clock_timestamp()))
            for row in rows:
                row.status, row.lease_token = "running", uuid.uuid4()
                row.lease_until = now + timedelta(seconds=LEASE_SECONDS)
                row.attempts += 1
                claimed.append({key: getattr(row, key) for key in (
                    "document_id", "lease_token", "object_key", "bucket", "vector_collection",
                    "vectors_deleted", "object_deleted",
                )})
        return claimed

    async def guard(self, session, identifier, token):
        row = await session.scalar(select(DocumentDeletion).where(
            DocumentDeletion.document_id == identifier,
        ).with_for_update().execution_options(populate_existing=True))
        now = await session.scalar(select(func.clock_timestamp()))
        if (row is None or row.status != "running" or row.lease_token != token
                or row.lease_until is None or row.lease_until <= now):
            raise CleanupLeaseLost()
        return row, now

    async def mark(self, identifier, token, **fields):
        async with self.transaction() as session:
            row, _ = await self.guard(session, identifier, token)
            for name, value in fields.items():
                setattr(row, name, value)

    async def finish(self, identifier, token):
        async with self.transaction() as session:
            row, now = await self.guard(session, identifier, token)
            if not row.vectors_deleted or not row.object_deleted:
                raise RuntimeError("Cleanup is not complete")
            row.status, row.completed_at, row.error_code = "completed", now, None
            row.lease_token = row.lease_until = None

    async def retry(self, identifier, token, exc):
        async with self.transaction() as session:
            row, now = await self.guard(session, identifier, token)
            row.status, row.error_code = "pending", type(exc).__name__[:80]
            row.next_attempt_at = now + timedelta(seconds=min(5 * 2 ** min(row.attempts - 1, 6), 300))
            row.lease_token = row.lease_until = None

    async def execute(self, item):
        identifier, token = item["document_id"], item["lease_token"]
        try:
            # Work finishes before the lease expires. Cancellation of native I/O
            # cannot be guaranteed; a late repeated delete still targets only the
            # old immutable object/document ID, never a re-uploaded document.
            async with asyncio.timeout(TASK_TIMEOUT):
                if not item["vectors_deleted"]:
                    if item["vector_collection"]:
                        await asyncio.wait_for(milvus_service.delete_document(str(identifier),
                            collection_name=item["vector_collection"], missing_ok=True), 15)
                    await self.mark(identifier, token, vectors_deleted=True)
                if not item["object_deleted"]:
                    await asyncio.wait_for(minio_service.delete(item["object_key"], bucket=item["bucket"]), 15)
                    await self.mark(identifier, token, object_deleted=True)
                # Other backend processes refresh their snapshots on version
                # changes. PostgreSQL access checks already reject stale hits.
                await asyncio.wait_for(bm25_service.delete_document(str(identifier)), 5)
                await self.finish(identifier, token)
        except CleanupLeaseLost:
            pass
        except asyncio.CancelledError:
            raise  # A new process recovers the durable lease after expiry.
        except Exception as exc:
            logger.warning("文件物理清理暂未完成，将自动重试 document_id=%s error=%s",
                           identifier, type(exc).__name__)
            with suppress(CleanupLeaseLost):
                await self.retry(identifier, token, exc)

    async def run_once(self):
        rows = await self.claim()
        # Gather all outcomes before continuing; a failed DB settlement must not
        # leave a detached worker mutating storage behind an expired lease.
        outcomes = await asyncio.gather(*(self.execute(row) for row in rows), return_exceptions=True)
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                raise outcome
        return len(rows)

    async def run(self):
        while True:
            try:
                await self.run_once()
            except Exception as exc:
                logger.warning("文件清理待办暂不可用（%s），保留数据库记录", type(exc).__name__)
            await asyncio.sleep(POLL_SECONDS)


document_deletions = DocumentDeletions()
