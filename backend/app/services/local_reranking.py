"""Score-only HTTP pooling and exact-pair in-flight sharing for local Qwen."""
from __future__ import annotations

import asyncio
import logging
import math
from collections import Counter

import httpx

logger = logging.getLogger(__name__)


def observe(future):
    if not future.cancelled():
        future.exception()


class LocalRerankingService:
    def __init__(self):
        self._client = None
        self._flights = {}
        self._readers = Counter()
        self._producers = {}
        self._closing = False

    @property
    def client(self):
        if self._closing:
            raise RuntimeError("本地重排服务正在关闭")
        if self._client is None:
            self._client = httpx.AsyncClient(trust_env=False,
                limits=httpx.Limits(max_connections=16, max_keepalive_connections=8, keepalive_expiry=60))
        return self._client

    async def scores(self, query, documents, *, cache, admission, headers, url, alias, seconds):
        if self._closing:
            raise RuntimeError("本地重排服务正在关闭")
        keys = cache.keys(query, documents)
        cached = await cache.lookup(keys)
        initial_hits = len(cached)
        if self._closing:
            raise RuntimeError("本地重排服务正在关闭")
        wanted, owned = {}, []
        for key, text in zip(keys, documents, strict=True):
            if key in cached or key in wanted:
                continue
            future = self._flights.get(key)
            if future is None:
                future = asyncio.get_running_loop().create_future()
                future.add_done_callback(observe)
                self._flights[key] = future
                owned.append((key, text, future))
            wanted[key] = future
            self._readers[future] += 1
        if owned:
            task = asyncio.create_task(self._produce(query, owned, cache, admission, headers, url, alias, seconds))
            self._producers[task] = {key: future for key, _, future in owned}
            task.add_done_callback(lambda done: self._producers.pop(done, None))
            task.add_done_callback(observe)
        logger.info("Qwen 重排评分：pairs=%d cached=%d shared=%d scheduled=%d",
                    len(keys), initial_hits, len(wanted) - len(owned), len(owned))
        try:
            values = await asyncio.gather(*(asyncio.shield(future) for future in wanted.values()))
            cached.update(zip(wanted, values, strict=True))
            return [cached[key] for key in keys]
        finally:
            for future in wanted.values():
                self._readers[future] -= 1
                if not self._readers[future]:
                    del self._readers[future]
            for task, group in list(self._producers.items()):
                if (not task.done() and not task.cancelling()
                        and not any(self._readers[future] for future in group.values())
                        and any(not future.done() for future in group.values())):
                    # A retry may already own the same key while an older task
                    # is releasing its GPU lease. Never touch that retry's flight.
                    for key, future in group.items():
                        if self._flights.get(key) is future:
                            del self._flights[key]
                        if not future.done():
                            future.cancel()
                    task.cancel()

    async def _produce(self, query, owned, cache, admission, headers, url, alias, seconds):
        try:
            async with asyncio.timeout(seconds):
                pending = [item for item in owned if self._readers[item[2]]]
                if not pending:
                    return
                async with admission("rerank", execution_seconds=seconds):
                    # A different process or a previous slow cache lookup may
                    # have filled the cache while this request waited for GPU.
                    current_keys = cache.keys(query, [text for _, text, _ in pending])
                    same = current_keys == [key for key, _, _ in pending]
                    recent = await cache.lookup(current_keys) if same else {}
                    misses = []
                    for key, text, future in pending:
                        if key in recent:
                            future.set_result(recent[key])
                        else:
                            misses.append((key, text, future))
                    if not misses:
                        return
                    logger.info("Qwen 重排推理：computed=%d late_cache_hits=%d", len(misses), len(recent))
                    response = await self.client.post(url, json={"model": alias, "query": query,
                        "documents": [text for _, text, _ in misses], "top_n": len(misses)},
                        headers=headers(), timeout=seconds)
                    response.raise_for_status()
                    fresh = {}
                    for item in response.json()["results"]:
                        index, score = item["index"], float(item["relevance_score"])
                        if (type(index) is not int or not 0 <= index < len(misses)
                                or misses[index][0] in fresh or not math.isfinite(score)):
                            raise RuntimeError("本地 Qwen 重排返回无效评分")
                        fresh[misses[index][0]] = score
                    if len(fresh) != len(misses):
                        raise RuntimeError("本地 Qwen 重排结果不完整")
                    if cache.keys(query, [text for _, text, _ in misses]) == [key for key, _, _ in misses]:
                        await cache.store(fresh)
                    for key, _, future in misses:
                        future.set_result(fresh[key])
        except BaseException as exc:
            for _, _, future in owned:
                if not future.done():
                    if isinstance(exc, asyncio.CancelledError):
                        future.cancel()
                    else:
                        future.set_exception(exc)
        finally:
            for key, _, future in owned:
                if not future.done():
                    future.cancel()
                if self._flights.get(key) is future:
                    del self._flights[key]

    async def close(self):
        self._closing = True
        tasks = list(self._producers)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for future in self._flights.values():
            if not future.done():
                future.cancel()
        self._flights.clear()
        if self._client is not None:
            await self._client.aclose()
            self._client = None
