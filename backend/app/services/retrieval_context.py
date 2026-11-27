"""Query-centred, contiguous source windows. No extra model calls or changed ranking."""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict

MAX_REFERENCE_CHARS = 600
_STOP = frozenset(
    (
        "什么",
        "怎么",
        "如何",
        "为什么",
        "请问",
        "介绍",
        "一下",
        "这个",
        "那个",
        "可以",
        "是否",
        "我们",
        "你们",
        "哪些",
        "区别",
    )
)


def query_terms(query):
    terms = set(re.findall(r"[a-zA-Z][a-zA-Z0-9_+.#/-]{1,63}", query.casefold()))
    for run in re.findall(r"[\u4e00-\u9fff]{2,}", query[:2000]):
        if len(run) <= 12 and run not in _STOP:
            terms.add(run)
        for length in (2, 3):
            terms.update(run[i : i + length] for i in range(len(run) - length + 1) if run[i : i + length] not in _STOP)
    return sorted(terms, key=lambda term: (-len(term), term))[:64]


def window_span(text, query, limit, *, required=None):
    """Maximise distinct query coverage; never stitch disjoint quotations."""
    if limit <= 0:
        return 0, 0
    if len(text) <= limit:
        return 0, len(text)
    lower, upper = 0, len(text) - limit
    if required is not None:
        left, right = required
        if right - left > limit:
            return window_span(text, query, limit)
        lower, upper = max(0, right - limit), min(left, upper)
    folded = text.lower()  # Position-based matching below skips expansions such as İ -> i + combining dot.
    positions = defaultdict(list)
    if len(folded) == len(text):
        for term in query_terms(query):
            cursor = 0
            for _ in range(12):
                found = folded.find(term, cursor)
                if found < 0:
                    break
                positions[term].append(found)
                cursor = found + len(term)
    events = defaultdict(int)
    events[lower] += 0
    events[upper + 1] += 0
    for term, places in positions.items():
        intervals = sorted((max(lower, point + len(term) - limit), min(upper, point)) for point in places)
        merged = []
        for left, right in intervals:
            if left > right:
                continue
            if merged and left <= merged[-1][1] + 1:
                merged[-1] = (merged[-1][0], max(right, merged[-1][1]))
            else:
                merged.append((left, right))
        for left, right in merged:
            weight = min(len(term), 12)
            events[left] += weight
            events[right + 1] -= weight
    current, best = 0, 0
    start = (lower + upper) // 2 if required is not None else lower
    points = sorted(events)
    for point, after in zip(points, points[1:], strict=False):
        current += events[point]
        if current > best:
            best, start = current, (point + after - 1) // 2
    if best == 0 and required is None:
        return 0, limit

    def score(start):
        return (
            sum(
                min(len(term), 12)
                for term, places in positions.items()
                if any(start <= point and point + len(term) <= start + limit for point in places)
            ),
            -start,
        )

    # Prefer a nearby sentence boundary while preserving the required hit and best-scoring terms.
    for match in re.finditer(r"[。！？!?；;\n]", text[max(0, start - 48) : min(len(text), start + 48)]):
        candidate = max(0, start - 48) + match.end()
        if lower <= candidate <= upper and score(candidate)[0] >= score(start)[0]:
            start = candidate
            break
    return start, start + limit


def select_reference(row, query, *, max_chars=MAX_REFERENCE_CHARS):
    raw = str(row.get("content") or "")
    meta = dict(row.get("chunk_metadata") or {})
    source, offset = meta.get("context_source", "chunk"), meta.get("context_start", 0)
    if type(offset) is not int:
        offset = 0
    text = raw
    parent = row.get("parent_context")
    verified = meta.get("retrieved_content_sha256") == hashlib.sha256(raw.encode()).hexdigest()
    left, right, base = meta.get("parent_start"), meta.get("parent_end"), meta.get("parent_context_start")
    required = None
    if (
        verified
        and isinstance(parent, str)
        and all(type(v) is int for v in (left, right, base))
        and 0 < right - left <= len(raw)
        and right - left < max_chars
    ):
        body = raw[-(right - left) :]
        start = left - base
        if start >= 0 and parent[start : start + len(body)] == body:
            text, source, offset, required = parent, "parent", base, (start, start + len(body))
    begin, end = window_span(text, query, max_chars, required=required)
    selected = text[begin:end]
    meta.update(context_source=source, context_start=offset + begin, context_end=offset + end)
    if source == "parent" and (
        type(left) is not int or type(right) is not int or offset + begin < left or offset + end > right
    ):
        # Parent expansion may cross pages. Do not label its contents with the child's page range.
        for key in ("page", "page_start", "page_end"):
            if key in meta:
                meta["hit_" + key] = meta.pop(key)
        meta["context_pages_unverified"] = True
    meta["truncated"] = bool(meta.get("truncated")) or begin > 0 or end < len(text)
    result = {key: value for key, value in row.items() if key not in ("parent_context", "citation_id")}
    result.update(content=selected, chunk_metadata=meta)
    return result
