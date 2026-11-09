"""FIFO, handoff and cache regressions. Native HTTP/model work is simulated."""
import asyncio
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, select, update

from app.core.config import settings
from app.core.models import LocalInferenceLease, LocalInferenceWaiter
from app.services import local_inference as scheduler
from app.services import local_model_runtime as runtime
from app.services.local_models import LocalEmbeddingService

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_TTS_DB_TESTS') != '1', reason='Requires explicit isolated PostgreSQL test opt-in')]


async def wait_queue(db, count):
    async with asyncio.timeout(3):
        while True:
            async with db() as session:
                actual = await session.scalar(select(func.count()).select_from(LocalInferenceWaiter))
            if actual == count:
                return
            await asyncio.sleep(.01)


async def test_all_four_models_share_fifo_and_never_overlap(db):
    order = []
    tasks = []

    async def run(kind):
        async with scheduler.local_inference(kind, execution_seconds=2):
            order.append(kind)
            await asyncio.sleep(.01)

    async with scheduler.local_inference('asr', execution_seconds=5):
        for index, kind in enumerate(('embedding', 'rerank', 'tts'), 1):
            tasks.append(asyncio.create_task(run(kind)))
            await wait_queue(db, index)
        assert order == []
    await asyncio.gather(*tasks)
    assert order == ['embedding', 'rerank', 'tts']
    await wait_queue(db, 0)
    async with db() as session:
        assert await session.get(LocalInferenceLease, scheduler.LOCAL_MLX_LEASE) is None


async def test_queue_capacity_and_cancellation_do_not_remove_running_owner(db, monkeypatch):
    monkeypatch.setattr(settings, 'LOCAL_INFERENCE_MAX_WAITERS', 1)

    async def waiting():
        async with scheduler.local_inference('embedding', execution_seconds=2):
            pytest.fail('Cancelled waiter must not start inference')

    async with scheduler.local_inference('asr', execution_seconds=5):
        task = asyncio.create_task(waiting())
        await wait_queue(db, 1)
        with pytest.raises(scheduler.LocalInferenceBusy, match='队列已满'):
            async with scheduler.local_inference('rerank', execution_seconds=2):
                pytest.fail('Queue overflow must be rejected')
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await wait_queue(db, 0)
        async with db() as session:
            assert await session.get(LocalInferenceLease, scheduler.LOCAL_MLX_LEASE) is not None


async def test_wait_timeout_removes_only_waiter(db, monkeypatch):
    async with scheduler.local_inference('tts', execution_seconds=5):
        monkeypatch.setattr(settings, 'LOCAL_INFERENCE_QUEUE_TIMEOUT', .05)
        with pytest.raises(scheduler.LocalInferenceBusy, match='排队超时'):
            async with scheduler.local_inference('asr', execution_seconds=2):
                pytest.fail('Timed-out waiter must not start')
        await wait_queue(db, 0)
        async with db() as session:
            assert await session.get(LocalInferenceLease, scheduler.LOCAL_MLX_LEASE) is not None


async def test_expired_lease_requires_recovery_before_new_inference(db, monkeypatch):
    observed = []
    async with db() as session:
        session.add(LocalInferenceLease(resource=scheduler.LOCAL_MLX_LEASE, token=uuid4(),
                                       expires_at=datetime.now(UTC) - timedelta(seconds=1)))
        await session.commit()

    async def prepare(kind, *, recovering):
        observed.append((kind, recovering))

    monkeypatch.setattr(scheduler, 'prepare_runtime', prepare)
    async with scheduler.local_inference('rerank', execution_seconds=2):
        assert observed == [('rerank', True)]


async def test_uncertain_native_cleanup_retains_fence_until_recovered(db, monkeypatch):
    async def failed_cleanup(*_):
        raise RuntimeError('simulated engine failed to confirm unload')

    monkeypatch.setattr(scheduler, 'recover_runtime', failed_cleanup)
    with pytest.raises(ValueError, match='upstream'):
        async with scheduler.local_inference('embedding', execution_seconds=2):
            raise ValueError('upstream')
    async with db() as session:
        row = await session.get(LocalInferenceLease, scheduler.LOCAL_MLX_LEASE)
        assert row is not None
        await session.execute(update(LocalInferenceLease).where(
            LocalInferenceLease.resource == scheduler.LOCAL_MLX_LEASE).values(
                expires_at=datetime.now(UTC) - timedelta(seconds=1)))
        await session.commit()
    observed = []

    async def prepare(kind, *, recovering):
        observed.append(recovering)

    monkeypatch.setattr(scheduler, 'prepare_runtime', prepare)
    async with scheduler.local_inference('asr', execution_seconds=2):
        assert observed == [True]


async def test_cached_embeddings_never_request_gpu_slot(db, monkeypatch):
    from app.services import local_models

    async def cached(texts):
        return {text: [1.0] for text in texts}

    def forbidden(*_, **kwargs):
        pytest.fail('Cache hit must not queue, unload or load native models')

    monkeypatch.setattr(local_models.embed_cache, 'lookup', cached)
    monkeypatch.setattr(local_models, 'local_inference', forbidden)
    service = LocalEmbeddingService()
    assert await service.embed(['same text', 'same text']) == [[1.0], [1.0]]
    assert service._client is None
    await service.close()


@pytest.mark.parametrize('kind,expected_embedding,expected_rerank', [
    ('asr', False, False), ('tts', False, False), ('embedding', True, False), ('rerank', False, True)])
async def test_handoff_unloads_other_resident_models_and_reuses_same_model(
        db, monkeypatch, kind, expected_embedding, expected_rerank):
    monkeypatch.setattr(settings, 'EMBEDDING_PROVIDER', 'ollama')
    monkeypatch.setattr(settings, 'RERANKER_PROVIDER', 'qwen')
    states = {'embedding': True, 'rerank': True}
    unloaded = []

    def handle(request):
        if request.url.path == '/api/ps':
            return httpx.Response(200, json={'models': [{'name': settings.OLLAMA_EMBEDDING_MODEL}]
                                           if states['embedding'] else []})
        if request.url.path == '/api/embed':
            states['embedding'] = False
            unloaded.append('embedding')
            return httpx.Response(200, json={'embeddings': []})
        if request.url.path == '/models':
            return httpx.Response(200, json={'data': [{'id': runtime.RERANKER_ALIAS,
                'status': {'value': 'loaded' if states['rerank'] else 'unloaded'}}]})
        if request.url.path == '/models/unload':
            states['rerank'] = False
            unloaded.append('rerank')
            return httpx.Response(200, json={'success': True})
        pytest.fail('Unexpected runtime request')

    original = httpx.AsyncClient
    monkeypatch.setattr(runtime.httpx, 'AsyncClient', lambda **kwargs: original(
        transport=httpx.MockTransport(handle), **kwargs))
    await runtime.prepare_runtime(kind)
    assert states == {'embedding': expected_embedding, 'rerank': expected_rerank}
    assert kind not in unloaded


async def test_optional_warm_retrieval_does_not_unload_between_retrieval_models(db, monkeypatch):
    monkeypatch.setattr(settings, 'LOCAL_INFERENCE_KEEP_RETRIEVAL_WARM', True)

    async def forbidden(*_):
        pytest.fail('Optional warm retrieval group must not evict its own models')

    monkeypatch.setattr(runtime, 'unload_embedding', forbidden)
    monkeypatch.setattr(runtime, 'unload_reranker', forbidden)
    await runtime.prepare_runtime('embedding')
    await runtime.prepare_runtime('rerank')
