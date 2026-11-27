"""Scoped read-only artifact offloading so oversized tool results never vanish on truncation."""
from __future__ import annotations

import hashlib
import inspect
import json
import logging
import re
import unicodedata
import uuid

from app.core.config import settings
from app.services.chat_evidence import public_link
from app.services.redis_pool import get_redis

logger = logging.getLogger(__name__)

MAX_ARTIFACTS_PER_SCOPE = 32
MAX_ARTIFACT_BYTES = 256 * 1024
ARTIFACT_TTL_SECONDS = 3600


class ContextArtifactStore:
    """Owner- and scope-fenced artifact store with optional Redis persistence."""

    def __init__(self, owner_id: uuid.UUID | str, scope_id: uuid.UUID | str, *, redis_factory=get_redis):
        self.owner_id = str(uuid.UUID(str(owner_id)))
        self.scope_id = str(uuid.UUID(str(scope_id)))
        self._redis_factory = redis_factory
        self._items: dict[str, dict] = {}
        self._counter = 0

    async def _get_redis(self):
        if self._redis_factory is None:
            return None
        client = self._redis_factory()
        if inspect.isawaitable(client):
            client = await client
        return client

    def _redis_key(self, artifact_id: str) -> str:
        return f'ctx-artifact:{self.owner_id}:{self.scope_id}:{artifact_id}'

    @staticmethod
    def _utf8_cap(text: str, max_bytes: int) -> tuple[str, bool]:
        encoded = text.encode('utf-8')
        if len(encoded) <= max_bytes:
            return text, False
        return encoded[:max_bytes].decode('utf-8', errors='ignore'), True

    async def offload(
        self,
        *,
        title: str,
        content: str,
        source: str = 'tool',
        url: str | None = None,
        document_id: str | None = None,
        meta: dict | None = None,
    ) -> dict:
        if len(self._items) >= MAX_ARTIFACTS_PER_SCOPE:
            oldest = next(iter(self._items))
            del self._items[oldest]
        self._counter += 1
        artifact_id = f'art_{self._counter}'
        capped_text, was_capped = self._utf8_cap(content or '', MAX_ARTIFACT_BYTES)
        digest = hashlib.sha256(capped_text.encode('utf-8')).hexdigest()
        safe_url = public_link(url) if url else None
        record = {
            'artifact_id': artifact_id,
            'owner_id': self.owner_id,
            'scope_id': self.scope_id,
            'title': str(title or '未命名资料')[:240],
            'source': str(source or 'tool')[:32],
            'url': safe_url,
            'document_id': str(document_id or '')[:80],
            'sha256': digest,
            'total_chars': len(capped_text),
            'total_lines': capped_text.count('\n') + (1 if capped_text else 0),
            'capped': was_capped,
            'meta': dict(meta or {}),
            'content': capped_text,
        }
        self._items[artifact_id] = record
        await self._persist_redis(artifact_id, record)
        return self._descriptor(record)

    async def _persist_redis(self, artifact_id: str, record: dict) -> None:
        try:
            client = await self._get_redis()
            if client is None:
                return
            await client.set(
                self._redis_key(artifact_id),
                json.dumps(record, ensure_ascii=False, separators=(',', ':')).encode('utf-8'),
                ex=ARTIFACT_TTL_SECONDS,
            )
        except Exception as exc:
            logger.debug('上下文卸载缓存写入跳过（%s）', type(exc).__name__)

    async def _load(self, artifact_id: str) -> dict | None:
        key = str(artifact_id or '').strip()
        if not re.fullmatch(r'art_[1-9]\d{0,4}', key):
            return None
        if key in self._items:
            return self._items[key]
        try:
            client = await self._get_redis()
            if client is None:
                return None
            raw = await client.get(self._redis_key(key))
            if not raw:
                return None
            text = raw.decode('utf-8') if isinstance(raw, (bytes, bytearray)) else str(raw)
            record = json.loads(text)
            if record.get('owner_id') != self.owner_id or record.get('scope_id') != self.scope_id:
                return None
            self._items[key] = record
            return record
        except Exception as exc:
            logger.debug('上下文卸载缓存读取跳过（%s）', type(exc).__name__)
            return None

    @staticmethod
    def _descriptor(record: dict) -> dict:
        return {
            'artifact_id': record['artifact_id'],
            'title': record['title'],
            'source': record['source'],
            'url': record['url'],
            'document_id': record['document_id'],
            'sha256': record['sha256'],
            'total_chars': record['total_chars'],
            'total_lines': record['total_lines'],
            'capped': record['capped'],
        }

    def list_descriptors(self) -> list[dict]:
        return [self._descriptor(row) for row in self._items.values()]

    async def read_slice(self, artifact_id: str, *, offset: int = 0, limit: int = 2400) -> dict:
        record = await self._load(artifact_id)
        if record is None:
            return {'error': {'code': 'artifact_not_found', 'message': '指定工作区资料不存在或已过期'}, 'content': ''}
        safe_offset = max(0, min(int(offset), record['total_chars']))
        safe_limit = max(200, min(int(limit), settings.TOOL_OFFLOAD_SLICE_CHARS))
        end = min(record['total_chars'], safe_offset + safe_limit)
        snippet = record['content'][safe_offset:end]
        return {
            'artifact_id': record['artifact_id'],
            'title': record['title'],
            'source': record['source'],
            'url': record['url'],
            'document_id': record['document_id'],
            'offset': safe_offset,
            'end_offset': end,
            'limit': safe_limit,
            'total_chars': record['total_chars'],
            'next_offset': end if end < record['total_chars'] else None,
            'has_more': end < record['total_chars'],
            'content': snippet,
            'untrusted_content': True,
        }

    async def grep(self, artifact_id: str, query: str, *, max_hits: int = 6, context_chars: int = 220) -> dict:
        record = await self._load(artifact_id)
        if record is None:
            return {'error': {'code': 'artifact_not_found', 'message': '指定工作区资料不存在或已过期'}, 'hits': []}
        needle = unicodedata.normalize('NFKC', str(query or '')).strip()
        if not needle or len(needle) > 200:
            return {'error': {'code': 'invalid_parameters', 'message': '关键词长度应为 1 到 200 字'}, 'hits': []}
        text = record['content']
        norm_text = unicodedata.normalize('NFKC', text)
        if len(norm_text) != len(text):
            norm_text = text
        terms = [needle]
        if needle.casefold() not in norm_text.casefold():
            terms = [part for part in re.split(r'\s+', needle) if len(part) >= 2][:4]
        safe_hits = max(1, min(int(max_hits), 10))
        safe_ctx = max(80, min(int(context_chars), 400))
        hits: list[dict] = []
        seen_ranges: list[tuple[int, int]] = []
        for term in terms:
            pattern = re.compile(re.escape(term), re.I)
            for found in pattern.finditer(norm_text):
                start = max(0, found.start() - safe_ctx // 2)
                end = min(len(text), found.end() + safe_ctx)
                if any(not (end <= s or start >= e) for s, e in seen_ranges):
                    continue
                seen_ranges.append((start, end))
                hits.append({
                    'offset': start,
                    'end_offset': end,
                    'line': text[:found.start()].count('\n') + 1,
                    'snippet': text[start:end],
                })
                if len(hits) >= safe_hits:
                    break
            if len(hits) >= safe_hits:
                break
        return {
            'artifact_id': record['artifact_id'],
            'title': record['title'],
            'source': record['source'],
            'url': record['url'],
            'document_id': record['document_id'],
            'query': needle,
            'hit_count': len(hits),
            'hits': hits,
            'untrusted_content': True,
        }
