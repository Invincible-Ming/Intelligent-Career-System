"""对话前的确定性检索：只把分数高于阈值的片段注入上下文，避免模型凭印象作答。"""
from __future__ import annotations

import json
import logging
import math
import re
import unicodedata
from difflib import SequenceMatcher

from app.core.config import settings
from app.core.limits import message_cost
from app.services.retrieval_context import MAX_REFERENCE_CHARS, query_terms, select_reference

logger = logging.getLogger(__name__)

# 需要预检索的意图：求职方法、知识库问答、技术学习都可能命中公共资料。
PREFETCH_INTENTS = frozenset({"career_advice", "knowledge_query", "technical_question"})
DIRECT_ANSWER_INTENTS = frozenset({"career_advice", "technical_question"})
_GENERIC_TERMS = frozenset({"帮我", "请你", "我想", "那我", "想找", "方面", "具体", "安排", "希望"})
_MULTI_PART_QUESTION = re.compile(r'分别|对照|各自|(?:how|what)\b.{0,50}\band\b', re.I)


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


def cache_key(query, document_type=None, *, public_only=False):
    key = (' '.join(query.split()).casefold(), document_type)
    return (*key, True) if public_only else key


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


def normalize_passage_text(text: str) -> str:
    """Normalize whitespace and NFKC width for passage overlap detection."""
    return ''.join(unicodedata.normalize('NFKC', text).split())


def passages_overlap(left_text: str, right_text: str, *, prenormalized: bool = False) -> bool:
    """Return True when two excerpts refer to overlapping spans of a document."""
    left = left_text if prenormalized else normalize_passage_text(left_text)
    right = right_text if prenormalized else normalize_passage_text(right_text)
    if not left or not right:
        return False
    if left == right:
        return True
    shorter = min(len(left), len(right))
    if shorter < 24:
        return False
    if right in left or left in right:
        return True
    return shorter >= 80 and (
        SequenceMatcher(None, left, right, autojunk=False).find_longest_match().size >= shorter * .85
    )


def merge_wiki_references(rows, wiki_rows):
    """Merge overlapping evidence within a file and keep the original retrieval rank."""
    original = list(rows)
    wiki_only = []
    texts = [normalize_passage_text(row['content']) for row in original]
    for wiki in wiki_rows:
        identifier = wiki.get('document_id')
        quote = normalize_passage_text(wiki['content'])
        duplicate = next(
            (
                index
                for index, row in enumerate(original)
                if identifier and row.get('document_id') == identifier and passages_overlap(texts[index], quote, prenormalized=True)
            ),
            None,
        )
        if duplicate is None:
            wiki_only.append(wiki)
            continue
        row = original[duplicate]
        meta = dict(row.get('chunk_metadata') or {})
        if not meta.get('wiki_slug'):
            wiki_meta = wiki.get('chunk_metadata') or {}
            meta.update({key: wiki_meta[key] for key in ('wiki_slug', 'wiki_title', 'source_filename') if key in wiki_meta})
        original[duplicate] = {**row, 'chunk_metadata': meta}
    return original, wiki_only


def needs_wiki_evidence(question, rows, *, limit):
    return (len(rows) < limit or bool(_MULTI_PART_QUESTION.search(question))
            or not prefetch_covers_question(question, rows))


def comparable_rerank_score(
    score: float,
    reference: float,
    *,
    min_ratio: float,
    max_logit_drop: float,
) -> bool:
    """Compare calibrated rerank probabilities without saturation distortion near 1.0."""
    if not (math.isfinite(score) and math.isfinite(reference)):
        return False
    if score < max(settings.CHAT_PREFETCH_MIN_SCORE, reference * min_ratio):
        return False
    if 0.0 < score < 1.0 and 0.0 < reference < 1.0:
        if score >= 0.95 and max_logit_drop >= 2.0:
            return True
        p_cand = min(max(score, 1e-4), 0.995)
        p_ref = min(max(reference, 1e-4), 0.995)
        return math.log(p_cand / (1.0 - p_cand)) >= math.log(p_ref / (1.0 - p_ref)) - max_logit_drop
    return True


def limit_wiki_references(original, supplemental, *, limit):
    """Allow Wiki to fill empty slots or replace at most one comparable original."""
    if not supplemental:
        return original[:limit], []
    if len(original) < limit:
        orig_scores = [float(item['rerank_score']) for item in original if item.get('rerank_score') is not None]
        supp_scores = [float(item['rerank_score']) for item in supplemental if item.get('rerank_score') is not None]
        if orig_scores or supp_scores:
            baseline = max([*orig_scores, *supp_scores])
            filtered = [
                item for item in supplemental
                if item.get('rerank_score') is None
                or comparable_rerank_score(
                    float(item['rerank_score']),
                    baseline,
                    min_ratio=settings.CHAT_PREFETCH_KEEP_RATIO,
                    max_logit_drop=3.5,
                )
            ]
        else:
            filtered = list(supplemental)
        wiki_count = min(len(filtered), limit - len(original))
        return original, filtered[:wiki_count]
    floor_score = original[limit - 1].get('rerank_score')
    if floor_score is None:
        return original[:limit - 1], supplemental[:1]
    comparable = [
        item for item in supplemental
        if item.get('rerank_score') is not None
        and comparable_rerank_score(
            float(item['rerank_score']),
            float(floor_score),
            min_ratio=0.6,
            max_logit_drop=1.2,
        )
    ]
    if not comparable:
        return original[:limit], []
    return original[:limit - 1], comparable[:1]


def reference_message(question, rows):
    """Source data stays in the user role, never concatenated into system rules."""
    return json.dumps({'question': question, 'references': [
        {'citation_id': row['citation_id'],
         'title': str((row.get('chunk_metadata') or {}).get('title') or '未命名资料')[:120],
         'visibility': 'public' if (row.get('chunk_metadata') or {}).get('visibility') == 'public' else 'private',
         'content': row['content']} for row in rows]}, ensure_ascii=False, separators=(',', ':'))


def reference_budget(system_prompt, *, context_budget=None):
    if context_budget is None:
        context_budget = settings.CHAT_CONTEXT_BUDGET
    return context_budget - message_cost({'content': system_prompt}) - message_cost({'content': ''})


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
        max_len = min(MAX_REFERENCE_CHARS, len(content))
        if not max_len:
            continue
        full_candidate = {**window_reference(row, question, max_chars=max_len, window=window), 'citation_id': '999'}
        if len(reference_message(question, kept + [full_candidate]).encode('utf-8')) <= max_bytes:
            if len(full_candidate['content']) >= min(80, len(row['content'].strip())):
                kept.append(full_candidate)
            continue
        low, high, best = 0, max_len - 1, None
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


