"""Read-only public-document transfer comparison; no model requests or document text output."""

from __future__ import annotations

import argparse
import asyncio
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
from app.services.document_access import public_document_clause
from app.services.document_projection import chunk_contents
from app.services.execution_manifest import fingerprint


async def run():
    async with AsyncSessionLocal() as session:
        ids = (
            await session.scalars(
                select(Document.id)
                .join(DocumentParse, DocumentParse.document_id == Document.id)
                .where(public_document_clause())
                .order_by(func.octet_length(cast(DocumentParse.chunks, String)).desc(), Document.id)
                .limit(5)
            )
        ).all()
    if not ids:
        raise ValueError("没有可用公共文档")
    modes = {
        "full_parse": [
            DocumentParse.text,
            DocumentParse.blocks,
            DocumentParse.chunks,
            DocumentParse.parents,
            DocumentParse.chunking_config,
        ],
        "full_chunks": [DocumentParse.chunks],
        "chunk_bodies": [chunk_contents().label("chunks")],
    }
    timings = {name: [] for name in modes}
    sizes, content_hashes = {}, {}
    for repeat in range(7):
        order = list(modes)
        if repeat % 2:
            order.reverse()
        for name in order:
            statement = (
                select(DocumentParse.document_id, *modes[name])
                .join(Document, Document.id == DocumentParse.document_id)
                .where(Document.id.in_(ids), public_document_clause())
                .order_by(Document.id)
            )
            async with AsyncSessionLocal() as session:
                start = time.perf_counter()
                rows = (await session.execute(statement)).all()
                timings[name].append(round((time.perf_counter() - start) * 1000, 3))
            sizes[name] = len(json.dumps([dict(r._mapping) for r in rows], ensure_ascii=False, default=str).encode())
            bodies = [
                [str(r.document_id), r.chunks if name == "chunk_bodies" else [c["content"] for c in r.chunks]]
                for r in rows
            ]
            content_hashes[name] = fingerprint(bodies)
    if len(set(content_hashes.values())) != 1:
        raise RuntimeError("正文或语料范围在对照期间变化")
    return {
        "documents": len(ids),
        "repeats": 7,
        "ordered_bodies_equal": True,
        "body_fingerprint": content_hashes["chunk_bodies"],
        "returned_json_bytes": sizes,
        "query_decode_ms": timings,
        "median_ms": {name: round(statistics.median(v), 3) for name, v in timings.items()},
        "scope": "同5篇公共文档；仅查询/解码及返回数据量；不代表数据库内部读取、进程RSS或完整检索速度。",
    }


async def main(args):
    try:
        result = await run()
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with open(args.output, "w", opener=lambda path, flags: os.open(path, flags, 0o600)) as output:
            json.dump(result, output, ensure_ascii=False, indent=2)
        print(json.dumps(result, ensure_ascii=False))
    finally:
        await close_database()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("evaluation_reports/document_projection/comparison.json"))
    asyncio.run(main(parser.parse_args()))
