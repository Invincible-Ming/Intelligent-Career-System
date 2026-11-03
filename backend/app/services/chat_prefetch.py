"""对话前的确定性检索：只把分数高于阈值的片段注入上下文，避免模型凭印象作答。"""
from __future__ import annotations

import json
import logging
import math

from app.core.config import settings

logger = logging.getLogger(__name__)

# 需要预检索的意图：求职方法、知识库问答、技术学习都可能命中公共资料。
PREFETCH_INTENTS = frozenset({"career_advice", "knowledge_query", "technical_question"})


def select_confident(results, *, min_score: float, keep_ratio: float, top_k: int):
    """按"绝对下限 + 相对首条比例"过滤，返回分数最高的若干条。

    两种检索来源的分数口径不同（hybrid 是融合分，关键词是覆盖率），
    因此除绝对阈值外再加一条相对规则：低于首条 keep_ratio 的视为弱相关。
    """
    rows = [row for row in (results or []) if isinstance(row, dict)]
    scored = []
    for row in rows:
        if not isinstance(row.get('content'), str) or not row['content'].strip():
            continue
        try:
            score = float(row.get('score') or 0)
        except (TypeError, ValueError):
            continue
        if math.isfinite(score):
            scored.append((score, row))
    if not scored:
        return []
    best = max(score for score, _ in scored)
    floor = max(min_score, best * keep_ratio)
    kept = [(score, row) for score, row in scored if score >= floor]
    kept.sort(key=lambda item: item[0], reverse=True)
    return [row for _, row in kept[:top_k]]


def cache_key(query, document_type=None):
    return (' '.join(query.split()).casefold(), document_type)


def select_chat_references(rows):
    # RRF ranks and keyword coverage are not BGE relevance scores. Never apply
    # the BGE threshold to those uncalibrated alternatives.
    rows = [r for r in rows if r.get('source') == 'hybrid_reranked']
    selected = select_confident(rows, min_score=settings.CHAT_PREFETCH_MIN_SCORE,
        keep_ratio=settings.CHAT_PREFETCH_KEEP_RATIO, top_k=settings.CHAT_PREFETCH_TOP_K)
    unique, seen = [], set()
    for row in selected:
        key = (str(row.get('document_id')), row['content'].strip())
        if key not in seen:
            seen.add(key)
            unique.append(row)
    return unique


def reference_message(question, rows):
    """Source data stays in the user role, never concatenated into system rules."""
    return json.dumps({'question': question, 'references': [
        {'citation_id': row['citation_id'],
         'title': str((row.get('chunk_metadata') or {}).get('title') or '未命名资料')[:120],
         'visibility': 'public' if (row.get('chunk_metadata') or {}).get('visibility') == 'public' else 'private',
         'content': row['content']} for row in rows]}, ensure_ascii=False, separators=(',', ':'))


def fit_reference_message(question, rows, evidence, *, max_bytes):
    """Budget complete JSON/envelope in UTF-8; only register snippets actually sent."""
    kept = []
    for row in rows:
        content = row['content'].strip()[:600]
        low, high, best = 0, len(content), None
        while low <= high:
            count = (low + high) // 2
            candidate = {**row, 'content': content[:count], 'citation_id': '999'}
            if len(reference_message(question, kept + [candidate]).encode('utf-8')) <= max_bytes:
                best, low = candidate, count + 1
            else:
                high = count - 1
        if best and len(best['content']) >= min(80, len(content)):
            if len(best['content']) < len(row['content']):
                best['chunk_metadata'] = {**(row.get('chunk_metadata') or {}), 'truncated': True}
            kept.append(best)
    if not kept:
        return question, []
    registered = evidence.references(kept)
    return reference_message(question, registered), registered


