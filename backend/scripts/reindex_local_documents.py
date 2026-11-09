"""Rebuild local document vectors in a NEW collection before switching back from ima.

Default: read-only preflight. --execute invokes Embedding and writes a new collection;
existing collections are never renamed, overwritten or removed.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import sys
from datetime import UTC, datetime
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
os.chdir(BACKEND)

from sqlalchemy import select

from app.core.config import settings
from app.core.database import AsyncSessionLocal, close_database
from app.core.models import Document, DocumentParse
from app.services.bailian import bailian_service
from app.services.local_models import close_local_models
from app.services.milvus_service import MilvusService


def stored_chunks(document, parsed) -> list[str]:
    if parsed is None or not parsed.chunks:
        raise ValueError(f"文档 {document.id} 缺少分块记录，停止重建，请先补齐解析数据")
    chunks = [item["content"] for item in parsed.chunks]
    if not all(isinstance(text, str) and text.strip() and len(text.encode()) <= 8192 for text in chunks):
        raise ValueError(f"文档 {document.id} 存在无效分块，停止重建")
    return chunks


async def rebuild(*, execute: bool, embedding_provider=None, activate=False) -> None:
    if activate:
        with socket.socket() as probe:
            if probe.connect_ex(('127.0.0.1', 8000)) == 0:
                raise RuntimeError('请先停止后端和文档 Worker，再激活新索引')
    if embedding_provider:
        settings.EMBEDDING_PROVIDER = embedding_provider
    target = MilvusService()
    target.collection = f"{settings.MILVUS_COLLECTION}_restore_{datetime.now(UTC).strftime('%Y%m%d%H%M%S%f')}"
    try:
        async with AsyncSessionLocal() as session:
            rows = (await session.execute(select(Document, DocumentParse).outerjoin(
                DocumentParse, DocumentParse.document_id == Document.id,
            ).where(Document.status == "ready").order_by(Document.id))).all()
        records = [(doc, stored_chunks(doc, parsed)) for doc, parsed in rows]
        print(f"待重建：{len(records)} 份文档，{sum(len(chunks) for _, chunks in records)} 个分块")
        if not execute:
            print("预检完成，未调用模型或修改向量库。追加 --execute 才会生成新索引。")
            return
        # The timestamped target must be new; do not reuse a potentially partial prior run.
        if await asyncio.to_thread(target.client.has_collection, collection_name=target.collection):
            raise RuntimeError("目标索引已存在，停止以免覆盖")
        await target.initialize()
        for index, (doc, chunks) in enumerate(records, 1):
            vectors = []
            for start in range(0, len(chunks), 10):
                vectors.extend(await bailian_service.embed(chunks[start:start + 10]))
            await target.insert(document_id=str(doc.id), owner_id=str(doc.owner_id),
                                document_type=doc.document_type, chunks=chunks, vectors=vectors)
            print(f"已完成 {index}/{len(records)} 份文档")
        if activate:
            from dotenv import set_key
            from sqlalchemy.dialects.postgresql import insert

            from app.core.models import DocumentSearchIndex
            from app.services.knowledge_index import knowledge_index_service
            from app.services.milvus_service import milvus_service

            # Flush before validating an exact row count. Original collection is retained.
            await asyncio.to_thread(target.client.flush, collection_name=target.collection)
            stats = await asyncio.to_thread(target.client.get_collection_stats, collection_name=target.collection)
            if int(stats['row_count']) != sum(len(chunks) for _, chunks in records):
                raise RuntimeError('新索引分块计数不一致，未切换')
            milvus_service.collection = target.collection
            signature = knowledge_index_service.signature()
            journal = BACKEND / '.local' / 'embedding_migrations' / (target.collection + '.json')
            journal.parent.mkdir(parents=True, exist_ok=True)
            async with AsyncSessionLocal() as session:
                previous = (await session.execute(select(DocumentSearchIndex))).scalars().all()
                journal.write_text(json.dumps({
                    'old_collection': settings.MILVUS_COLLECTION, 'new_collection': target.collection,
                    'old_indexes': [{'id': str(r.document_id), 'signature': r.signature, 'status': r.status}
                                    for r in previous],
                }, ensure_ascii=False, indent=2))
                for doc, chunks in records:
                    current = await session.get(DocumentParse, doc.id, with_for_update=True)
                    current_doc = await session.get(Document, doc.id, with_for_update=True)
                    if current_doc is None or current_doc.status != 'ready' or stored_chunks(doc, current) != chunks:
                        raise RuntimeError('重建期间文档发生变化，未切换')
                    stmt = insert(DocumentSearchIndex).values(document_id=doc.id, signature=signature, status='ready')
                    await session.execute(stmt.on_conflict_do_update(
                        index_elements=[DocumentSearchIndex.document_id],
                        set_={'signature': signature, 'status': 'ready', 'error_message': None,
                              'updated_at': datetime.now(UTC)}))
                await session.commit()
            # Activate only with the application/workers stopped; .env is the source of truth.
            set_key(str(BACKEND / '.env'), 'EMBEDDING_PROVIDER', settings.EMBEDDING_PROVIDER)
            set_key(str(BACKEND / '.env'), 'MILVUS_COLLECTION', target.collection)
            print(f'已切换，新索引 {target.collection}；旧索引保留。回退记录：{journal}')
        print("新索引构建完成。停止后端，在 .env 中设置以下两项，再启动后端：")
        print("KNOWLEDGE_PROVIDER=milvus")
        print(f"MILVUS_COLLECTION={target.collection}")
    finally:
        await target.close()
        await close_local_models()
        await bailian_service.close()
        await close_database()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="调用模型并构建新索引；保留所有原有索引")
    parser.add_argument('--embedding-provider', choices=['bailian', 'ollama'])
    parser.add_argument('--activate', action='store_true', help='切换 .env 和数据库索引标记；先停止后端和 Worker')
    args = parser.parse_args()
    if args.activate and not args.execute:
        parser.error('--activate requires --execute')
    asyncio.run(rebuild(execute=args.execute, embedding_provider=args.embedding_provider, activate=args.activate))
