"""Bounded score-only cache. No documents, owner lists or search results are cached.

Candidates must come from the current permission-filtered retrieval. A cached
scalar can only score the exact query/text pair supplied by that retrieval.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import time
from collections import OrderedDict
from pathlib import Path

from redis.exceptions import RedisError

from app.core.config import settings
from app.services.redis_pool import get_redis


def model_identity():
    # The preset changes on service restart/model replacement. Do not hash or
    # read the large weights on every request; stat the actual blob instead.
    preset = Path(__file__).resolve().parents[3] / 'deploy/.local/qwen_reranker.ini'
    signature = None
    try:
        path = next(line.split('=', 1)[1].strip() for line in preset.read_text().splitlines()
                    if line.startswith('model ='))
        stat = Path(path).stat()
        signature = (path, stat.st_size, stat.st_mtime_ns, preset.stat().st_mtime_ns)
    except (OSError, StopIteration):
        pass
    return ['qwen-pair-v1', settings.QWEN_RERANK_URL, settings.QWEN_RERANK_MODEL,
            settings.RERANK_CACHE_REVISION, signature]


class RerankCache:
    def __init__(self):
        self.local = OrderedDict()
        self.skip_until = 0.0

    def keys(self, query, documents):
        identity = model_identity()
        return ["career:rerank:v1:" + hashlib.sha256(json.dumps(
            [identity, query, text], ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
                for text in documents]

    def remember(self, key, score):
        self.local[key] = (score, time.monotonic() + settings.RERANK_CACHE_TTL)
        self.local.move_to_end(key)
        while len(self.local) > settings.RERANK_CACHE_LOCAL_ENTRIES:
            self.local.popitem(last=False)

    async def lookup(self, keys):
        if not settings.RERANK_CACHE_ENABLED:
            return {}
        found = {}
        for key in keys:
            hit = self.local.get(key)
            if hit is not None and hit[1] > time.monotonic():
                found[key] = hit[0]
                self.local.move_to_end(key)
            elif hit is not None:
                del self.local[key]
        missing = [key for key in keys if key not in found]
        if not missing or time.monotonic() < self.skip_until:
            return found
        try:
            async with asyncio.timeout(.25):
                values = await get_redis().mget(missing)
            for key, raw in zip(missing, values, strict=True):
                if raw is None:
                    continue
                try:
                    score = float(raw)
                except (ValueError, TypeError):
                    continue
                if math.isfinite(score):
                    found[key] = score
                    self.remember(key, score)
        except (RedisError, TimeoutError):
            self.skip_until = time.monotonic() + 30
        return found

    async def store(self, values):
        if not settings.RERANK_CACHE_ENABLED or not values:
            return
        for key, score in values.items():
            self.remember(key, score)
        if time.monotonic() < self.skip_until:
            return
        try:
            async with asyncio.timeout(.25):
                async with get_redis().pipeline(transaction=False) as pipe:
                    for key, score in values.items():
                        pipe.set(key, repr(score), ex=settings.RERANK_CACHE_TTL)
                    await pipe.execute()
        except (RedisError, TimeoutError):
            self.skip_until = time.monotonic() + 30


rerank_cache = RerankCache()
