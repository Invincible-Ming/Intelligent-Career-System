"""Database-backed limits for capability-authenticated speech requests.

Tickets replace the bearer header only; they never bypass resource admission.
Existing expiring lease tables keep limits effective across API workers.
"""
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import anyio
from fastapi import HTTPException
from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.limits import speech_timeout
from app.core.models import LocalInferenceLease, OperationLease
from app.security.auth import consume_limits


@asynccontextmanager
async def speech_admission(owner_id):
    # Cached/replayed audio also consumes request allowance, but no app credits.
    await consume_limits([
        (f"speech-minute:{owner_id}", 60, settings.TTS_REQUESTS_PER_MINUTE),
        (f"speech-day:{owner_id}", 86400, settings.TTS_REQUESTS_PER_DAY),
    ])
    token = uuid4()
    resource = None
    async with AsyncSessionLocal() as db:
        # Use the same lock as ordinary heavy operations, so ASR/review and TTS
        # cannot independently exceed the user's existing concurrency limit.
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                         {"key": str(owner_id)})
        await db.execute(delete(OperationLease).where(
            OperationLease.owner_id == owner_id, OperationLease.expires_at <= func.now()))
        active = (await db.execute(select(func.count()).select_from(OperationLease).where(
            OperationLease.owner_id == owner_id))).scalar_one()
        if active >= settings.MAX_CONCURRENT_OPERATIONS:
            raise HTTPException(429, "同时执行的操作过多，请等待当前任务结束", headers={"Retry-After": "5"})
        expiry = datetime.now(UTC) + timedelta(seconds=speech_timeout() + 10)
        for slot in range(settings.TTS_MAX_CONCURRENT_REQUESTS):
            candidate = f"tts:{slot}"
            claim = insert(LocalInferenceLease).values(resource=candidate, token=token, expires_at=expiry)
            claim = claim.on_conflict_do_update(
                index_elements=[LocalInferenceLease.resource],
                set_={"token": token, "expires_at": expiry},
                where=LocalInferenceLease.expires_at <= func.now())
            if (await db.execute(claim.returning(LocalInferenceLease.token))).scalar_one_or_none() is not None:
                resource = candidate
                break
        if resource is None:
            raise HTTPException(429, "朗读服务正在忙，请稍后重试", headers={"Retry-After": "5"})
        db.add(OperationLease(id=token, owner_id=owner_id, expires_at=expiry))
        await db.commit()
    try:
        yield
    finally:
        with anyio.CancelScope(shield=True):
            async with AsyncSessionLocal() as db:
                await db.execute(delete(OperationLease).where(OperationLease.id == token))
                await db.execute(delete(LocalInferenceLease).where(
                    LocalInferenceLease.resource == resource, LocalInferenceLease.token == token))
                await db.commit()
