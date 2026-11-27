"""Exact-pair cache/dedup regressions: no model loading or paid calls."""
import json
import time
from contextlib import asynccontextmanager

import httpx
import pytest

from app.core.config import settings
from app.services import local_models
from app.services import rerank_cache as cache_module
from app.services.rerank_cache import RerankCache


@pytest.fixture
def harness(monkeypatch):
    cache = RerankCache()
    cache.skip_until = time.monotonic() + 3600  # Local layer only, no external Redis.
    monkeypatch.setattr(local_models, 'rerank_cache', cache)
    calls, slots = [], []

    @asynccontextmanager
    async def slot(*_, **kwargs):
        slots.append(1)
        yield

    def respond(request):
        body = json.loads(request.content)
        calls.append(body)
        return httpx.Response(200, json={'results': [
            {'index': index, 'relevance_score': len(text) / 1000}
            for index, text in enumerate(body['documents'])]})

    original = httpx.AsyncClient
    monkeypatch.setattr(local_models.httpx, 'AsyncClient',
                        lambda **kwargs: original(transport=httpx.MockTransport(respond), **kwargs))
    monkeypatch.setattr(local_models, 'local_inference', slot)
    monkeypatch.setattr(local_models, 'rerank_headers', lambda: {})
    return cache, calls, slots


@pytest.mark.asyncio
async def test_duplicates_computed_once_cache_returns_only_current_candidates(harness):
    _, calls, slots = harness
    results = [{'document_id': 'private-a', 'content': '相同的正文', 'score': .1},
               {'document_id': 'public-b', 'content': '相同的正文', 'score': .2}]
    ranked = await local_models.rerank_qwen('问题', results, 5)
    assert len(calls[0]['documents']) == 1 and len(ranked) == 2
    # The second owner is only allowed public-b: cached scores never resurrect a.
    fresh = await local_models.rerank_qwen('问题', [results[1]], 5)
    assert [r['document_id'] for r in fresh] == ['public-b']
    assert fresh[0]['rrf_score'] == .2
    assert len(calls) == len(slots) == 1
    assert ranked[0]['rerank_score'] == ranked[1]['rerank_score']


@pytest.mark.asyncio
async def test_changed_text_query_and_model_version_invalidate(harness, monkeypatch):
    _, calls, _ = harness
    await local_models.rerank_qwen('问题', [{'content': '原文'}], 1)
    await local_models.rerank_qwen('问题', [{'content': '更新原文'}], 1)
    await local_models.rerank_qwen('新问题', [{'content': '更新原文'}], 1)
    monkeypatch.setattr(settings, 'RERANK_CACHE_REVISION', 'changed')
    await local_models.rerank_qwen('新问题', [{'content': '更新原文'}], 1)
    assert len(calls) == 4


@pytest.mark.asyncio
async def test_partial_hits_only_compute_misses_and_keep_max_window_score(harness, monkeypatch):
    _, calls, _ = harness
    monkeypatch.setattr(settings, 'QWEN_RERANK_CHARS', 128)
    text = 'a' * 128 + 'b' * 35
    first = await local_models.rerank_qwen('问题', [{'content': text}], 1)
    assert first[0]['score'] == .128
    await local_models.rerank_qwen('问题', [{'content': text}, {'content': 'new'}], 2)
    assert calls[-1]['documents'] == ['new']


@pytest.mark.asyncio
async def test_local_cache_size_and_expiry(harness, monkeypatch):
    cache, calls, _ = harness
    monkeypatch.setattr(settings, 'RERANK_CACHE_LOCAL_ENTRIES', 2)
    for text in ('a', 'bb', 'ccc'):
        await local_models.rerank_qwen('问题', [{'content': text}], 1)
    assert len(cache.local) == 2
    for key, (score, _) in list(cache.local.items()):
        cache.local[key] = (score, 0)
    await local_models.rerank_qwen('问题', [{'content': 'ccc'}], 1)
    assert len(calls) == 4


@pytest.mark.asyncio
async def test_failed_or_incomplete_response_is_not_cached(harness, monkeypatch):
    cache, _, _ = harness
    original = httpx.AsyncClient
    # harness patched httpx globally; use a real client class from the module.
    from httpx._client import AsyncClient
    monkeypatch.setattr(local_models.httpx, 'AsyncClient', lambda **kwargs: AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={'results': []})), **kwargs))
    with pytest.raises(RuntimeError, match='不完整'):
        await local_models.rerank_qwen('问题', [{'content': '正文'}], 1)
    assert not cache.local
    monkeypatch.setattr(local_models.httpx, 'AsyncClient', original)


@pytest.mark.asyncio
async def test_redis_corrupt_scores_are_misses_and_finite_scores_are_reused(monkeypatch):
    class Redis:
        async def mget(self, _):
            return [b'.75', b'nan', b'not-a-score']

    monkeypatch.setattr(cache_module, 'get_redis', Redis)
    cache = RerankCache()
    assert await cache.lookup(['a', 'b', 'c']) == {'a': .75}
    assert list(cache.local) == ['a']


@pytest.mark.asyncio
async def test_redis_failure_falls_back_without_repeated_network_attempts(monkeypatch):
    from redis.exceptions import ConnectionError
    attempts = []

    class Redis:
        async def mget(self, _):
            attempts.append(1)
            raise ConnectionError('simulated connection failure')

    monkeypatch.setattr(cache_module, 'get_redis', Redis)
    cache = RerankCache()
    assert await cache.lookup(['a']) == {}
    assert await cache.lookup(['a']) == {}
    assert len(attempts) == 1 and cache.skip_until > time.monotonic()
