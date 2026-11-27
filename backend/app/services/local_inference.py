"""One leased execution slot and a bounded cross-process FIFO for local models."""
import asyncio
import logging
import time
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import anyio
from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.execution_context import execution_context
from app.core.models import LocalInferenceLease, LocalInferenceWaiter
from app.services.execution_tracing import record_timings
from app.services.local_model_runtime import prepare_runtime, recover_runtime

# Preserve compatibility with in-flight ASR/TTS jobs during a rolling restart.
LOCAL_MLX_LEASE = 'local-mlx'
logger = logging.getLogger(__name__)


class LocalInferenceBusy(RuntimeError):
    code = 'queue_timeout'


async def _queue_lock(db):
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('local-inference-queue', 0))"))


async def _enqueue(identifier, kind):
    async with AsyncSessionLocal() as db:
        await _queue_lock(db)
        await db.execute(delete(LocalInferenceWaiter).where(LocalInferenceWaiter.expires_at <= func.now()))
        count = await db.scalar(select(func.count()).select_from(LocalInferenceWaiter))
        if count >= settings.LOCAL_INFERENCE_MAX_WAITERS:
            raise LocalInferenceBusy('本机模型等待队列已满，请稍后再试')
        db.add(LocalInferenceWaiter(id=identifier, kind=kind, expires_at=datetime.now(UTC) + timedelta(
            seconds=settings.LOCAL_INFERENCE_QUEUE_TIMEOUT)))
        await db.commit()


async def _claim(identifier, execution_seconds):
    async with AsyncSessionLocal() as db:
        await _queue_lock(db)
        await db.execute(delete(LocalInferenceWaiter).where(LocalInferenceWaiter.expires_at <= func.now()))
        first = await db.scalar(select(LocalInferenceWaiter.id).order_by(
            LocalInferenceWaiter.created_at, LocalInferenceWaiter.id).limit(1))
        if first != identifier:
            return None
        old = await db.get(LocalInferenceLease, LOCAL_MLX_LEASE)
        recovering = old is not None and old.expires_at <= datetime.now(UTC)
        expiry = datetime.now(UTC) + timedelta(seconds=execution_seconds + settings.LOCAL_INFERENCE_HANDOFF_TIMEOUT + 30)
        claim = insert(LocalInferenceLease).values(resource=LOCAL_MLX_LEASE, token=identifier, expires_at=expiry)
        claim = claim.on_conflict_do_update(index_elements=[LocalInferenceLease.resource],
            set_={'token': identifier, 'expires_at': expiry}, where=LocalInferenceLease.expires_at <= func.now())
        token = (await db.execute(claim.returning(LocalInferenceLease.token))).scalar_one_or_none()
        if token is None:
            return None
        await db.execute(delete(LocalInferenceWaiter).where(LocalInferenceWaiter.id == identifier))
        await db.commit()
        return recovering


async def _cleanup(identifier, *, release=True):
    async with AsyncSessionLocal() as db:
        await db.execute(delete(LocalInferenceWaiter).where(LocalInferenceWaiter.id == identifier))
        if release:
            await db.execute(delete(LocalInferenceLease).where(
                LocalInferenceLease.resource == LOCAL_MLX_LEASE, LocalInferenceLease.token == identifier))
        await db.commit()


@asynccontextmanager
async def local_inference(kind, *, execution_seconds):
    """Never hold a DB connection while waiting, loading weights or inferring.

The lease covers runtime handoff, inference and cleanup. A failed HTTP-model
cleanup retains the lease until expiry; the next owner forcibly unloads stale
resident models before starting. Only project-mediated calls are coordinated.
"""
    if kind not in ('asr', 'tts', 'embedding', 'rerank'):
        raise ValueError('Unknown local model kind')
    identifier = uuid.uuid4()
    release = True
    started = time.monotonic()
    context = execution_context.get()
    timings = []
    phase, phase_started, phase_at = 'queue', started, datetime.now(UTC)
    def finished(status='completed'):
        timings.append({'name': 'local_' + kind + '_' + phase,
            'kind': 'local_queue' if phase == 'queue' else 'local', 'status': status,
            'duration_ms': max(0, round((time.monotonic() - phase_started) * 1000)),
            'started_at': phase_at, 'ended_at': datetime.now(UTC)})
    try:
        await _enqueue(identifier, kind)
        deadline = started + settings.LOCAL_INFERENCE_QUEUE_TIMEOUT
        while True:
            if time.monotonic() >= deadline:
                raise LocalInferenceBusy('本机模型排队超时，请稍后重试')
            recovering = await _claim(identifier, execution_seconds)
            if recovering is not None:
                break
            await asyncio.sleep(.1)
        queued_ms = round((time.monotonic() - started) * 1000)
        finished()
        phase, phase_started, phase_at = 'handoff', time.monotonic(), datetime.now(UTC)
        try:
            async with asyncio.timeout(execution_seconds + settings.LOCAL_INFERENCE_HANDOFF_TIMEOUT):
                await prepare_runtime(kind, recovering=recovering)
                finished()
                phase, phase_started, phase_at = 'inference', time.monotonic(), datetime.now(UTC)
                logger.info('本地模型获得执行名额：kind=%s queue_ms=%s', kind, queued_ms)
                yield
                finished()
                phase = None
        except BaseException:
            with anyio.CancelScope(shield=True):
                try:
                    await recover_runtime(kind)
                except Exception:
                    release = False
                    logger.warning('本地模型未确认释放，保留租约等待回收：kind=%s', kind)
            raise
    except BaseException as exc:
        if phase is not None:
            finished('cancelled' if isinstance(exc, asyncio.CancelledError) else 'failed')
        raise
    finally:
        with anyio.CancelScope(shield=True):
            try:
                await _cleanup(identifier, release=release)
            finally:
                await record_timings(context, timings)
