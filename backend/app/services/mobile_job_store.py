"""PostgreSQL owns mobile task identity, progress and capacity; Redis is expendable."""
from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import JSON, case, func, select, text, update
from sqlalchemy.dialects.postgresql import insert

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.models import MobileJob
from app.services.task_events import publish_job_event

LEASE_SECONDS = 45
TERMINAL = frozenset({"completed", "paused", "failed", "cancelled"})
INTERRUPTED = "执行连接已中断，请先查看任务历史，确认结果后再决定是否重新提交"
STOPPED = "任务已停止，已产生的模型用量仍会结算"


class MobileLeaseLost(Exception):
    pass


class MobileCancelRequested(Exception):
    pass


def public_job(row):
    return {"job_id": str(row.client_request_id), "kind": row.kind, "status": row.status,
            "run_id": row.run_id or "", "message": row.message, "error": row.error,
            "created_at": str(row.created_at.timestamp()), "result": row.result,
            "failure_code": row.failure_code or "", "retry_required": bool(row.retry_required), "attempt_count": row.attempt_count or 0}


class MobileJobStore:
    def __init__(self, factory=None):
        self.factory = factory

    @asynccontextmanager
    async def transaction(self):
        async with asyncio.timeout(5), (self.factory or AsyncSessionLocal)() as session:
            await session.execute(text("SET LOCAL lock_timeout = '2s'"))
            yield session
            await session.commit()

    async def _row(self, session, owner, identifier):
        row = await session.scalar(select(MobileJob).where(
            MobileJob.owner_id == owner, MobileJob.client_request_id == identifier,
        ).with_for_update().execution_options(populate_existing=True))
        if row is None:
            raise HTTPException(404, "任务不存在，请查看任务历史")
        return row

    async def _expire(self, session, row):
        now = await session.scalar(select(func.clock_timestamp()))
        if row.status not in TERMINAL and (row.lease_until is None or row.lease_until <= now):
            row.status, row.error = "failed", INTERRUPTED
            row.lease_token = row.lease_until = None

    async def admit(self, owner, identifier, kind, signature):
        async with self.transaction() as session:
            # All API processes serialize only this short admission transaction.
            await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('mobile-job-admission',0))"))
            row = await session.get(MobileJob, (owner, identifier))
            if row is not None:
                # Existing IDs never receive a new lease, including failed jobs.
                row = await self._row(session, owner, identifier)
                if row.request_signature != signature:
                    raise HTTPException(409, "同一请求编号不能用于不同操作")
                await self._expire(session, row)
                state, token = public_job(row), None
            else:
                await session.execute(update(MobileJob).where(
                    MobileJob.status.in_(("queued", "running")),
                    MobileJob.lease_until <= func.clock_timestamp(),
                ).values(status="failed", error=INTERRUPTED, lease_token=None, lease_until=None))
                active = await session.scalar(select(func.count()).select_from(MobileJob).where(
                    MobileJob.lease_token.is_not(None), MobileJob.lease_until > func.clock_timestamp(),
                ))
                if active >= settings.MOBILE_JOB_MAX_WORKERS:
                    raise HTTPException(429, "当前任务较多，请稍后提交", headers={"Retry-After": "3"})
                token = uuid.uuid4()
                row = MobileJob(owner_id=owner, client_request_id=identifier, kind=kind,
                                request_signature=signature, status="queued", message="任务已提交", error="",
                                lease_token=token,
                                lease_until=func.clock_timestamp() + timedelta(seconds=LEASE_SECONDS))
                session.add(row)
                await session.flush()
                state = public_job(row)
        return state, token

    async def load(self, owner, identifier, *, cancel=False):
        if not cancel:
            return await self.read_status(owner, identifier)
        async with self.transaction() as session:
            row = await self._row(session, owner, identifier)
            await self._expire(session, row)
            if cancel and row.status not in TERMINAL:
                row.cancel_requested = True
            state = public_job(row)
        await publish_job_event(owner, identifier, state)
        return state

    async def read_status(self, owner, identifier):
        """One nonlocking projection; never fetch task inputs during polling."""
        fields = (MobileJob.client_request_id, MobileJob.kind, MobileJob.status, MobileJob.run_id,
                  MobileJob.message, MobileJob.error, MobileJob.created_at, MobileJob.failure_code,
                  MobileJob.retry_required, MobileJob.attempt_count, MobileJob.lease_until,
                  (MobileJob.payload.is_not(None) & (MobileJob.payload != JSON.NULL)).label("durable"),
                  func.clock_timestamp().label("now"),
                  case((MobileJob.status.in_(TERMINAL), MobileJob.result), else_=None).label("result"))
        async with asyncio.timeout(5), (self.factory or AsyncSessionLocal)() as session:
            row = (await session.execute(select(*fields).where(
                MobileJob.owner_id == owner, MobileJob.client_request_id == identifier))).mappings().one_or_none()
            if row is None:
                raise HTTPException(404, "任务不存在，请查看任务历史")
            values = dict(row)
            # Legacy work has no checkpoint recovery. Project expiry without a
            # write; every legacy writer independently checks its lease too.
            if not values["durable"] and values["status"] not in TERMINAL and (
                    values["lease_until"] is None or values["lease_until"] <= values["now"]):
                values.update(status="failed", error=INTERRUPTED, result=None)
            return public_job(SimpleNamespace(**values))

    async def _guard(self, session, owner, identifier, token, *, allow_cancel=False):
        row = await self._row(session, owner, identifier)
        now = await session.scalar(select(func.clock_timestamp()))
        if row.lease_token != token or row.lease_until is None or row.lease_until <= now:
            raise MobileLeaseLost("任务执行资格已失效")
        if row.cancel_requested and not allow_cancel:
            raise MobileCancelRequested()
        return row, now

    async def renew(self, owner, identifier, token):
        async with self.transaction() as session:
            row, now = await self._guard(session, owner, identifier, token)
            row.lease_until = now + timedelta(seconds=LEASE_SECONDS)

    async def progress(self, owner, identifier, token, **fields):
        state = None
        async with self.transaction() as session:
            row, _ = await self._guard(session, owner, identifier, token)
            if row.status not in TERMINAL:
                for key, value in fields.items():
                    setattr(row, key, value)
                state = public_job(row)
        if state is not None:
            await publish_job_event(owner, identifier, state)

    async def finish(self, owner, identifier, token, **fields):
        async with self.transaction() as session:
            row, _ = await self._guard(session, owner, identifier, token, allow_cancel=True)
            # A completed SSE result must survive an error/disconnect during cleanup.
            if row.status not in TERMINAL:
                if row.cancel_requested:
                    fields = {"status": "cancelled", "error": STOPPED}
                for key, value in fields.items():
                    setattr(row, key, value)
            row.lease_token = row.lease_until = None
            state = public_job(row)
        await publish_job_event(owner, identifier, state)

    async def import_legacy(self, owner, identifier, signature, record):
        """Keep old Redis identities as tombstones; never restart an uncertain paid task."""
        status = record.get("status")
        terminal = status in TERMINAL
        async with self.transaction() as session:
            await session.execute(insert(MobileJob).values(
                owner_id=owner, client_request_id=identifier, request_signature=signature,
                kind=str(record.get("kind") or "unknown")[:16], status=status if terminal else "failed",
                run_id=str(record.get("run_id") or "")[:64] or None,
                message=str(record.get("message") or "旧任务记录")[:600],
                error=str(record.get("error") or "")[:600] if terminal else INTERRUPTED,
                result=record.get("result"), cancel_requested=False,
            ).on_conflict_do_nothing(index_elements=["owner_id", "client_request_id"]))
