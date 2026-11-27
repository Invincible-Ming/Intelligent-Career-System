"""Shared exact-pair computation; HTTP, scheduler and models are simulated."""
import asyncio
import json
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio

from app.core.config import settings
from app.services import local_models
from app.services.rerank_cache import RerankCache


@pytest_asyncio.fixture
async def pooled(monkeypatch):
    cache = RerankCache()
    cache.skip_until = time.monotonic() + 3600
    state = SimpleNamespace(calls=[], clients=[], block=False, fail=False, cancelled=False,
                            entered=asyncio.Event(), release=asyncio.Event())
    gate = asyncio.Lock()

    @asynccontextmanager
    async def admission(*args, **kwargs):
        async with gate:
            yield

    async def respond(request):
        body = json.loads(request.content)
        state.calls.append(body)
        state.entered.set()
        if state.block:
            try:
                await state.release.wait()
            except asyncio.CancelledError:
                state.cancelled = True
                raise
        return httpx.Response(200, json={"results": [] if state.fail else [
            {"index": i, "relevance_score": len(text) / 1000} for i, text in enumerate(body["documents"])]})

    original = httpx.AsyncClient
    def client(**kwargs):
        instance = original(transport=httpx.MockTransport(respond), **kwargs)
        state.clients.append(instance)
        return instance

    monkeypatch.setattr(local_models, "rerank_cache", cache)
    monkeypatch.setattr(local_models, "local_inference", admission)
    monkeypatch.setattr(local_models, "rerank_headers", lambda: {})
    monkeypatch.setattr(local_models.httpx, "AsyncClient", client)
    yield state, cache
    await local_models.close_local_models()
    assert all(client.is_closed for client in state.clients)


async def rank(texts, owner="one"):
    return await local_models.rerank_qwen("same question", [
        {"content": text, "document_id": owner + str(i), "score": .01} for i, text in enumerate(texts)], 10)


@pytest.mark.asyncio
async def test_identical_requests_share_one_call_and_http_pool(pooled):
    state, _ = pooled
    state.block = True
    a, b = asyncio.create_task(rank(["a", "bb"])), asyncio.create_task(rank(["a", "bb"], "two"))
    await state.entered.wait()
    await asyncio.sleep(.01)
    state.release.set()
    first, second = await asyncio.gather(a, b)
    assert len(state.calls) == 1
    assert all(row["document_id"].startswith("one") for row in first)
    assert all(row["document_id"].startswith("two") for row in second)
    await rank(["new passage"])
    assert len(state.calls) == 2 and len(state.clients) == 1


@pytest.mark.asyncio
async def test_overlapping_batches_only_compute_shared_pair_once(pooled):
    state, _ = pooled
    a, b = await asyncio.gather(rank(["a", "bb"]), rank(["bb", "ccc"], "two"))
    computed = [text for call in state.calls for text in call["documents"]]
    assert sorted(computed) == ["a", "bb", "ccc"]
    assert len(a) == len(b) == 2


@pytest.mark.asyncio
async def test_cancelling_one_waiter_preserves_other_request(pooled):
    state, _ = pooled
    state.block = True
    a, b = asyncio.create_task(rank(["shared"])), asyncio.create_task(rank(["shared"], "two"))
    await state.entered.wait()
    await asyncio.sleep(.01)
    a.cancel()
    await asyncio.gather(a, return_exceptions=True)
    assert not state.cancelled and not b.done()
    state.release.set()
    assert (await b)[0]["document_id"].startswith("two")
    assert len(state.calls) == 1


@pytest.mark.asyncio
async def test_last_waiter_cancel_stops_unused_work_and_allows_retry(pooled):
    state, cache = pooled
    state.block = True
    request = asyncio.create_task(rank(["shared"]))
    await state.entered.wait()
    request.cancel()
    await asyncio.gather(request, return_exceptions=True)
    for _ in range(20):
        if state.cancelled:
            break
        await asyncio.sleep(.005)
    assert state.cancelled and not cache.local
    state.block = False
    assert await rank(["shared"])
    assert len(state.calls) == 2


@pytest.mark.asyncio
async def test_waiting_gpu_slot_rechecks_cache_before_computing(pooled, monkeypatch):
    state, cache = pooled
    @asynccontextmanager
    async def admission(*args, **kwargs):
        # Simulate another API/Worker filling Redis while this process queues.
        await cache.store(dict.fromkeys(cache.keys("same question", ["shared"]), .75))
        yield
    monkeypatch.setattr(local_models, "local_inference", admission)
    assert (await rank(["shared"]))[0]["score"] == .75
    assert not state.calls and not state.clients


@pytest.mark.asyncio
async def test_failed_shared_response_clears_flights_and_is_not_cached(pooled):
    state, cache = pooled
    state.fail = True
    results = await asyncio.gather(rank(["shared"]), rank(["shared"]), return_exceptions=True)
    assert all(isinstance(item, RuntimeError) for item in results)
    assert not cache.local
    state.fail = False
    assert await rank(["shared"])
    assert len(state.calls) == 2


@pytest.mark.asyncio
async def test_changed_model_revision_cannot_join_old_flight(pooled, monkeypatch):
    state, _ = pooled
    state.block = True
    first = asyncio.create_task(rank(["shared"]))
    await state.entered.wait()
    monkeypatch.setattr(settings, "RERANK_CACHE_REVISION", "new-version")
    second = asyncio.create_task(rank(["shared"]))
    await asyncio.sleep(.01)
    state.release.set()
    await asyncio.gather(first, second)
    assert len(state.calls) == 2


@pytest.mark.asyncio
async def test_cancel_retry_cancel_during_old_gpu_cleanup_never_starts_new_inference(pooled, monkeypatch):
    state, _ = pooled
    state.block = True
    cleaning, release, queued = asyncio.Event(), asyncio.Event(), asyncio.Event()
    gate = asyncio.Lock()
    entered = 0

    @asynccontextmanager
    async def admission(*args, **kwargs):
        nonlocal entered
        entered += 1
        first = entered == 1
        if not first:
            queued.set()
        async with gate:
            try:
                yield
            finally:
                if first:
                    cleaning.set()
                    # The real lease handoff shields cleanup from cancellation.
                    while not release.is_set():
                        try:
                            await asyncio.shield(release.wait())
                        except asyncio.CancelledError:
                            pass

    monkeypatch.setattr(local_models, "local_inference", admission)
    first = asyncio.create_task(rank(["shared"]))
    second = None
    try:
        await asyncio.wait_for(state.entered.wait(), 2)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        await asyncio.wait_for(cleaning.wait(), 2)
        second = asyncio.create_task(rank(["shared"]))
        await asyncio.wait_for(queued.wait(), 2)
        second.cancel()
        await asyncio.gather(second, return_exceptions=True)
        release.set()
        # Wait for both producers, including the old shielded cleanup.
        await asyncio.wait_for(local_models.close_local_models(), 2)
        assert len(state.calls) == 1
    finally:
        release.set()
        first.cancel()
        if second:
            second.cancel()
        await asyncio.gather(first, *([second] if second else []), return_exceptions=True)


@pytest.mark.asyncio
async def test_finished_scores_do_not_cancel_normal_gpu_cleanup(pooled, monkeypatch):
    state, _ = pooled
    cleaning, release = asyncio.Event(), asyncio.Event()
    cancelled = False

    @asynccontextmanager
    async def admission(*args, **kwargs):
        nonlocal cancelled
        try:
            yield
        finally:
            cleaning.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled = True
                raise

    monkeypatch.setattr(local_models, "local_inference", admission)
    try:
        assert await rank(["shared"])
        await asyncio.wait_for(cleaning.wait(), 2)
        await asyncio.sleep(0)
        assert not cancelled  # The result is ready; normal lease cleanup must finish.
        assert len(state.calls) == 1
    finally:
        release.set()
