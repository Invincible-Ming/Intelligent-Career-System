"""Local Ollama embeddings and llama.cpp's GGUF reranking (no cloud fallback)."""
from __future__ import annotations

import asyncio
import math
import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from weakref import WeakKeyDictionary

import httpx

from app.core.config import settings
from app.services.embed_cache import embed_cache
from app.services.local_inference import local_inference
from app.services.local_model_runtime import RERANKER_ALIAS


def rerank_headers():
    path = Path(__file__).resolve().parents[3] / 'deploy/.local/qwen_reranker.key'
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, 'x', opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
            f.write(secrets.token_urlsafe(32))
    except FileExistsError:
        pass
    return {'Authorization': 'Bearer ' + path.read_text().strip()}


def embedding_identity():
    if settings.EMBEDDING_PROVIDER == 'ollama':
        return ['ollama-v1', settings.OLLAMA_BASE_URL, settings.OLLAMA_EMBEDDING_MODEL,
                'raw-text-v1']
    return [settings.BAILIAN_BASE_URL, settings.BAILIAN_EMBEDDING_MODEL]


@dataclass(frozen=True)
class EmbeddingRequest:
    url: str
    model: str
    dimension: int
    batch_size: int
    timeout: float
    keep_alive: str

    @classmethod
    def current(cls):
        return cls(settings.OLLAMA_BASE_URL.rstrip('/') + '/api/embed', settings.OLLAMA_EMBEDDING_MODEL,
                   settings.EMBEDDING_DIMENSION, settings.LOCAL_EMBED_BATCH_SIZE, settings.LOCAL_MODEL_TIMEOUT,
                   settings.LOCAL_EMBED_KEEP_ALIVE)


def _observe_done(future):
    # Every caller can disconnect. Retrieve exceptions to avoid orphan warnings.
    if not future.cancelled():
        future.exception()


class LocalEmbeddingService:
    """One HTTP pool and per-text in-flight map per process/event loop."""

    def __init__(self):
        self._client = None
        self._flights = {}
        self._producers = set()
        self._closing = False

    @property
    def client(self):
        if self._closing:
            raise RuntimeError('本地 Embedding 服务正在关闭')
        if self._client is None:
            self._client = httpx.AsyncClient(
                trust_env=False, timeout=settings.LOCAL_MODEL_TIMEOUT,
                limits=httpx.Limits(max_connections=16, max_keepalive_connections=8, keepalive_expiry=60),
            )
        return self._client

    async def embed(self, texts):
        texts = [text.strip() for text in texts if text and text.strip()]
        if not texts:
            return []
        if self._closing:
            raise RuntimeError('本地 Embedding 服务正在关闭')
        cached = await embed_cache.lookup(texts)
        pending = list(dict.fromkeys(text for text in texts if text not in cached))
        if not pending:
            return [cached[text] for text in texts]
        if self._closing:
            raise RuntimeError('本地 Embedding 服务正在关闭')
        spec = EmbeddingRequest.current()
        wanted, owned = {}, []
        # No await between checking and reserving: concurrent callers join the
        # same future even when their batches overlap only partially.
        for text in pending:
            key = embed_cache.key(text)
            future = self._flights.get(key)
            if future is None:
                future = asyncio.get_running_loop().create_future()
                future.add_done_callback(_observe_done)
                self._flights[key] = future
                owned.append((text, key, future))
            wanted[text] = future
        if owned:
            task = asyncio.create_task(self._produce(owned, spec))
            self._producers.add(task)
            task.add_done_callback(self._producers.discard)
            task.add_done_callback(_observe_done)
        values = await asyncio.gather(*(asyncio.shield(future) for future in wanted.values()))
        cached.update(zip(wanted, values, strict=True))
        return [cached[text] for text in texts]

    async def _produce(self, owned, spec):
        try:
            # A slow Redis lookup could have returned an old miss just after
            # another producer finished. Recheck while our reservations are held.
            async with asyncio.timeout(spec.timeout):
                same_namespace = all(embed_cache.key(text) == key for text, key, _ in owned)
                recent = await embed_cache.lookup([text for text, _, _ in owned]) if same_namespace else {}
                pending = []
                for text, key, future in owned:
                    if text in recent:
                        future.set_result(recent[text])
                    else:
                        pending.append((text, key, future))
                for start in range(0, len(pending), spec.batch_size):
                    entries = pending[start:start + spec.batch_size]
                    batch = [text for text, _, _ in entries]
                    async with local_inference('embedding', execution_seconds=spec.timeout):
                        response = await self.client.post(spec.url, json={
                            'model': spec.model, 'input': batch, 'truncate': False,
                            'keep_alive': spec.keep_alive, 'options': {'num_ctx': 4096},
                        }, timeout=spec.timeout)
                        response.raise_for_status()
                    vectors = response.json()['embeddings']
                    if len(vectors) != len(batch) or any(
                        len(v) != spec.dimension or not all(math.isfinite(x) for x in v)
                        or not any(v) for v in vectors
                    ):
                        raise RuntimeError('本地 Embedding 返回数量、维度或数值无效')
                    if all(embed_cache.key(text) == key for text, key, _ in entries):
                        await embed_cache.store(batch, vectors)
                    for (_, _, future), vector in zip(entries, vectors, strict=True):
                        future.set_result(vector)
        except asyncio.CancelledError:
            for _, _, future in owned:
                if not future.done():
                    future.cancel()
            raise
        except Exception as exc:
            for _, _, future in owned:
                if not future.done():
                    future.set_exception(exc)
        finally:
            for _, key, future in owned:
                if self._flights.get(key) is future:
                    del self._flights[key]

    async def close(self):
        self._closing = True
        producers = list(self._producers)
        for task in producers:
            task.cancel()
        await asyncio.gather(*producers, return_exceptions=True)
        # Also cancel reservations whose producer was cancelled before first run.
        for future in self._flights.values():
            if not future.done():
                future.cancel()
        self._flights.clear()
        if self._client is not None:
            await self._client.aclose()
            self._client = None


_embedding_services = WeakKeyDictionary()


def _embedding_service():
    loop = asyncio.get_running_loop()
    service = _embedding_services.get(loop)
    if service is None:
        service = LocalEmbeddingService()
        _embedding_services[loop] = service
    return service


async def embed_local(texts):
    return await _embedding_service().embed(texts)


async def close_local_models():
    """Called on backend, document worker and evaluation CLI shutdown."""
    loop = asyncio.get_running_loop()
    service = _embedding_services.get(loop)
    if service is not None:
        try:
            await service.close()
        finally:
            if _embedding_services.get(loop) is service:
                del _embedding_services[loop]


async def rerank_qwen(query, results, top_k):
    # Bound each request but preserve relevant tails through overlapping windows.
    documents, owners = [], []
    size = settings.QWEN_RERANK_CHARS
    for owner, result in enumerate(results):
        text = str(result.get('content', ''))
        for start in range(0, max(1, len(text)), size - 100):
            documents.append(text[start:start + size])
            owners.append(owner)
            if start + size >= len(text):
                break
    scores = [float('-inf')] * len(results)
    async with local_inference('rerank', execution_seconds=settings.LOCAL_MODEL_TIMEOUT):
        async with httpx.AsyncClient(trust_env=False, timeout=settings.LOCAL_MODEL_TIMEOUT) as client:
            response = await client.post(settings.QWEN_RERANK_URL.rstrip('/') + '/rerank', json={
                'model': RERANKER_ALIAS,
                'query': query[:1000], 'documents': documents, 'top_n': len(documents),
            }, headers=rerank_headers())
            response.raise_for_status()
            ranked = response.json()['results']
    seen = set()
    for item in ranked:
        index, score = item['index'], float(item['relevance_score'])
        if not isinstance(index, int) or not 0 <= index < len(documents) or index in seen or not math.isfinite(score):
            raise RuntimeError('本地 Qwen 重排返回无效评分')
        seen.add(index)
        scores[owners[index]] = max(scores[owners[index]], score)
    if len(seen) != len(documents):
        raise RuntimeError('本地 Qwen 重排结果不完整')
    output = [dict(result, rrf_score=float(result.get('rrf_score', result.get('score', 0))),
                   rerank_score=score, score=score, source='hybrid_reranked', reranker='qwen')
              for result, score in zip(results, scores, strict=True)]
    return sorted(output, key=lambda item: item['score'], reverse=True)[:top_k]
