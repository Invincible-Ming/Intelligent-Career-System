"""Read-only public-corpus BM25 CPU comparison. No inference or paid API requests."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import statistics
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
os.chdir(BACKEND)

from sqlalchemy import select

from app.core.database import AsyncSessionLocal, close_database
from app.core.models import Document, DocumentParse
from app.services.bm25_service import BM25Chunk, _build_snapshot, _search_snapshot, tokenize
from app.services.document_access import public_document_clause
from app.services.execution_manifest import fingerprint


def scan_search(snapshot, token_sets, query, allowed, published, top_k=20):
    """Previous scan + library scoring + full stable sort, with the same scope."""
    tokens = tokenize(query)
    if not tokens:
        return []
    visible = set(snapshot.owner_positions.get("benchmark-user", ()))
    allowed_positions = set()
    for identifier in published:
        visible.update(snapshot.document_positions.get(identifier, ()))
    for identifier in allowed:
        allowed_positions.update(snapshot.document_positions.get(identifier, ()))
    positions = sorted(visible.intersection(allowed_positions, snapshot.type_positions.get("knowledge", ())))
    terms = set(tokens)
    selected = [position for position in positions if terms.intersection(token_sets[position])]
    if not selected:
        return []
    scores = snapshot.model.get_batch_scores(tokens, selected)
    ranked = sorted(zip(scores, selected, strict=True), key=lambda item: item[0], reverse=True)
    return [
        {
            "document_id": snapshot.chunks[i].document_id,
            "document_type": snapshot.chunks[i].document_type,
            "content": snapshot.chunks[i].content,
            "score": round(float(score), 6),
            "source": "bm25",
        }
        for score, i in ranked[:top_k]
    ]


async def run(repeats):
    async with AsyncSessionLocal() as session:
        rows = (
            await session.execute(
                select(Document.id, DocumentParse.chunks)
                .join(DocumentParse, DocumentParse.document_id == Document.id)
                .where(public_document_clause())
                .order_by(Document.id)
            )
        ).all()
    chunks = [
        BM25Chunk(
            f"{identifier}-{index}", str(identifier), "__public_knowledge__", "knowledge", content["content"].strip()
        )
        for identifier, children in rows
        for index, content in enumerate(children)
        if content.get("content", "").strip()
    ]
    if not chunks:
        raise ValueError("没有可用公共文档")
    snapshot = _build_snapshot(chunks)
    token_sets = [set(tokens) for tokens in snapshot.tokenized_corpus]
    queries = [
        case["query"]
        for case in json.loads((BACKEND / "app/evaluation/public_regression_20.json").read_text())["test_cases"]
    ]
    identifiers = tuple(str(identifier) for identifier, _ in rows)

    def before(query):
        return scan_search(snapshot, token_sets, query, identifiers, identifiers)

    def after(query):
        return _search_snapshot(snapshot, query, "benchmark-user", "knowledge", 20, identifiers, identifiers)

    # Warm both paths and assert exact IDs, text, scores and ordering before timing.
    hits = []
    for query in queries:
        old, new = before(query), after(query)
        if old != new:
            raise RuntimeError("BM25 对照不一致，不能报告为等价优化")
        hits.append(len(new))
    timings = {"scan": [], "postings": []}
    for round_index in range(repeats):
        modes = [("scan", before), ("postings", after)]
        if round_index % 2:
            modes.reverse()
        for name, search in modes:
            start = time.perf_counter()
            for query in queries:
                search(query)
            timings[name].append(round((time.perf_counter() - start) * 1000, 3))
    return {
        "documents": len(rows),
        "chunks": len(chunks),
        "queries": len(queries),
        "repeats": repeats,
        "sample_fingerprint": fingerprint(
            [(chunk.chunk_id, hashlib.sha256(chunk.content.encode()).hexdigest()) for chunk in chunks]
        ),
        "queries_fingerprint": fingerprint(queries),
        "top_k": 20,
        "results_equal": True,
        "result_counts": hits,
        "batch_ms": timings,
        "median_batch_ms": {name: round(statistics.median(values), 3) for name, values in timings.items()},
        "auxiliary_container_bytes": {
            "old_token_sets": sys.getsizeof(token_sets) + sum(sys.getsizeof(item) for item in token_sets),
            "new_postings_and_lengths": sys.getsizeof(snapshot.term_positions)
            + sum(sys.getsizeof(item) for item in snapshot.term_positions.values())
            + sys.getsizeof(snapshot.document_lengths),
        },
        "scope": "公共语料、20个开发问题、暖缓存的BM25 CPU路径；辅助容器大小不等于RSS，不含共享字符串/整数，不代表完整RAG提速。",
    }


async def main(args):
    try:
        result = await run(args.repeats)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with open(args.output, "w", opener=lambda path, flags: os.open(path, flags, 0o600)) as output:
                json.dump(result, output, ensure_ascii=False, indent=2)
        print(json.dumps(result, ensure_ascii=False))
    finally:
        await close_database()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, choices=range(3, 16), default=9)
    parser.add_argument("--output", type=Path)
    asyncio.run(main(parser.parse_args()))
