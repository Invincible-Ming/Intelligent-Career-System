"""对话前的确定性检索：只把分数高于阈值的片段注入上下文，避免模型凭印象作答。"""
from __future__ import annotations

import json
import logging
import math
import re

from app.core.config import settings
from app.core.limits import message_cost
from app.services.retrieval_context import MAX_REFERENCE_CHARS, query_terms, select_reference

logger = logging.getLogger(__name__)

# 需要预检索的意图：求职方法、知识库问答、技术学习都可能命中公共资料。
PREFETCH_INTENTS = frozenset({"career_advice", "knowledge_query", "technical_question"})
DIRECT_ANSWER_INTENTS = frozenset({"career_advice", "technical_question"})
_GENERIC_TERMS = frozenset({"帮我", "请你", "我想", "那我", "想找", "方面", "具体", "安排", "希望"})


def prefetch_covers_question(question, references):
    """Use only fitted, reranked passages to check topic coverage for general advice."""
    terms = set(query_terms(question)) - _GENERIC_TERMS
    identifiers = {term for term in terms if term.isascii()}
    patterns = {term: re.compile(r"(?<![a-z0-9_])" + re.escape(term) + r"(?![a-z0-9_])") for term in identifiers}
    chinese = terms - identifiers
    coverage = set()
    supporting = 0
    for reference in references:
        body = reference["content"].strip().casefold()
        if len(body) < 80 or reference.get("source") != "hybrid_reranked":
            continue
        matched = {term for term, pattern in patterns.items() if pattern.search(body)}
        hits = matched | {term for term in chinese if term in body}
        if len(hits) >= 2 and (matched or not identifiers):
            supporting += 1
            coverage.update(matched)
    return supporting >= 2 and identifiers <= coverage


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


def deduplicate_references(rows, *, top_k):
    """Preserve upstream rank, including valid negative BM25 scores."""
    if top_k <= 0:
        return []
    unique, seen = [], set()
    for row in rows:
        content = row.get('content')
        if not isinstance(content, str) or not content.strip():
            continue
        key = (str(row.get('document_id')), content.strip())
        if key not in seen:
            seen.add(key)
            unique.append(row)
            if len(unique) >= top_k:
                break
    return unique


def select_chat_references(rows, *, min_score=None, keep_ratio=None, top_k=None):
    # RRF ranks and keyword coverage are not BGE relevance scores. Never apply
    # the BGE threshold to those uncalibrated alternatives.
    rows = [r for r in rows if r.get('source') == 'hybrid_reranked']
    selected = select_confident(rows,
        min_score=settings.CHAT_PREFETCH_MIN_SCORE if min_score is None else min_score,
        keep_ratio=settings.CHAT_PREFETCH_KEEP_RATIO if keep_ratio is None else keep_ratio,
        top_k=settings.CHAT_PREFETCH_TOP_K if top_k is None else top_k)
    return deduplicate_references(selected, top_k=len(selected))


def reference_message(question, rows):
    """Source data stays in the user role, never concatenated into system rules."""
    return json.dumps({'question': question, 'references': [
        {'citation_id': row['citation_id'],
         'title': str((row.get('chunk_metadata') or {}).get('title') or '未命名资料')[:120],
         'visibility': 'public' if (row.get('chunk_metadata') or {}).get('visibility') == 'public' else 'private',
         'content': row['content']} for row in rows]}, ensure_ascii=False, separators=(',', ':'))


def reference_budget(system_prompt):
    return settings.CHAT_CONTEXT_BUDGET - message_cost({'content': system_prompt}) - 32


def chat_retrieval_profile():
    """Effective single-turn KB policy; callers persist a copy, not live defaults."""
    return {'search_mode': 'hybrid', 'context_mode': 'chat', 'reference_window': 'query',
        'candidate_k': max(settings.CHAT_PREFETCH_TOP_K, settings.HYBRID_RECALL_K),
        'fusion_k': max(settings.CHAT_PREFETCH_TOP_K, settings.RERANKER_CANDIDATE_K),
        'top_k': settings.CHAT_PREFETCH_TOP_K,
        'enable_reranker': settings.RERANKER_ENABLED,
        'reranker_top_k': settings.RERANKER_TOP_K,
        'rrf_dense_weight': settings.HYBRID_RRF_DENSE_WEIGHT,
        'rrf_bm25_weight': settings.HYBRID_RRF_BM25_WEIGHT,
        'overlap_filter': settings.HYBRID_OVERLAP_FILTER,
        'overlap_threshold': settings.HYBRID_OVERLAP_THRESHOLD,
        'rerank_min_score': settings.CHAT_PREFETCH_MIN_SCORE,
        'rerank_keep_ratio': settings.CHAT_PREFETCH_KEEP_RATIO,
        'reference_max_chars': MAX_REFERENCE_CHARS, 'context_budget_bytes': settings.CHAT_CONTEXT_BUDGET}


def window_reference(row, question, *, max_chars=MAX_REFERENCE_CHARS, window='query'):
    if window == 'prefix':
        # Controlled legacy baseline: retain the child's prefix, not a parent
        # expansion or a second query-centred crop during byte-budget fitting.
        return select_reference({k: v for k, v in row.items() if k != 'parent_context'}, '', max_chars=max_chars)
    if window != 'query':
        raise ValueError('未知引用窗口策略')
    return select_reference(row, question, max_chars=max_chars)


def fit_reference_message(question, rows, evidence, *, max_bytes, window='query'):
    """Budget complete JSON/envelope in UTF-8; only register snippets actually sent."""
    kept = []
    for row in rows:
        content = window_reference(row, question, window=window)['content']
        low, high, best = 0, min(MAX_REFERENCE_CHARS, len(content)), None
        while low <= high:
            count = (low + high) // 2
            candidate = {**window_reference(row, question, max_chars=count, window=window), 'citation_id': '999'}
            if len(reference_message(question, kept + [candidate]).encode('utf-8')) <= max_bytes:
                best, low = candidate, count + 1
            else:
                high = count - 1
        if best and len(best['content']) >= min(80, len(row['content'].strip())):
            kept.append(best)
    if not kept:
        return question, []
    registered = evidence.references(kept)
    return reference_message(question, registered), registered


