"""Read-only comparison on public documents. No embedding, reranking or paid model requests."""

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

from sqlalchemy import String, cast, func, select

from app.core.database import AsyncSessionLocal, close_database
from app.core.models import Document, DocumentParse
from app.services.chunk_context import parent_window, projection_statement
from app.services.document_access import public_document_clause
from app.services.execution_manifest import fingerprint


async def run(count=5, repeats=3):
    size = func.octet_length(cast(DocumentParse.chunks, String)) + func.octet_length(
        cast(DocumentParse.parents, String)
    )
    async with AsyncSessionLocal() as session:
        sample = (
            await session.execute(
                select(Document.id, DocumentParse.chunks[0].label("child"), size.label("bytes"))
                .join(DocumentParse, DocumentParse.document_id == Document.id)
                .where(public_document_clause(), func.jsonb_array_length(DocumentParse.chunks) > 0)
                .order_by(size.desc(), Document.id)
                .limit(count)
            )
        ).all()
    keys = [(r.id, hashlib.sha256(r.child["content"].encode()).hexdigest()) for r in sample]
    if not keys:
        raise ValueError("没有可用公共文档")
    timings = {"full_sidecars": [], "matched_projection": []}
    sizes = {}
    old, new = None, None
    for round_index in range(repeats):
        order = (
            ("full_sidecars", "matched_projection") if round_index % 2 == 0 else ("matched_projection", "full_sidecars")
        )
        for mode in order:
            async with AsyncSessionLocal() as session:
                query = (
                    (
                        select(DocumentParse.document_id, DocumentParse.chunks, DocumentParse.parents)
                        .join(Document, Document.id == DocumentParse.document_id)
                        .where(Document.id.in_([k[0] for k in keys]), public_document_clause())
                    )
                    if mode == "full_sidecars"
                    else projection_statement(keys, None)
                )
                start = time.perf_counter()
                rows = (await session.execute(query)).all()
                timings[mode].append(round((time.perf_counter() - start) * 1000, 3))
            sizes[mode] = len(json.dumps([dict(r._mapping) for r in rows], ensure_ascii=False, default=str).encode())
            if mode == "full_sidecars":
                old = rows
            else:
                new = rows
    if len(old) != len(keys) or len(new) != len(keys):
        raise ValueError("样本状态在对照期间变化，结果不可比较")
    lookup = {str(row.document_id): row for row in old}
    equivalent = True
    for record in new:
        full = lookup[str(record.document_id)]
        child = next(c for c in full.chunks if c.get("content_hash") == record.content_hash)
        parent = next(
            (p["content"] for p in full.parents if str(p["parent_id"]) == str(child.get("parent_id"))),
            child.get("parent_text", ""),
        )
        expected = parent_window(parent, child) or child["content"]
        effective = record.parent_context or child["content"]
        expected_meta = {k: v for k, v in child.items() if k not in ("content", "parent_text", "content_hash")}
        equivalent &= expected == effective and expected_meta == record.metadata
    return {
        "sample": "largest_public_documents_first_child",
        "documents": len(keys),
        "repeats": repeats,
        "sample_fingerprint": fingerprint([(str(k), h) for k, h in keys]),
        "effective_contexts_equal": equivalent,
        "returned_json_bytes": sizes,
        "round_trip_ms": timings,
        "median_ms": {k: round(statistics.median(v), 3) for k, v in timings.items()},
        "scope": "只测数据库查询、结果解码与返回数据量；不代表检索召回率、模型准确率或完整回答速度。",
    }


async def main(args):
    try:
        result = await run(args.documents, args.repeats)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with open(args.output, "w", opener=lambda p, flags: os.open(p, flags, 0o600)) as output:
                json.dump(result, output, ensure_ascii=False, indent=2)
        print(json.dumps(result, ensure_ascii=False))
    finally:
        await close_database()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--documents", type=int, choices=range(1, 11), default=5)
    parser.add_argument("--repeats", type=int, choices=range(1, 8), default=3)
    parser.add_argument("--output", type=Path)
    asyncio.run(main(parser.parse_args()))
