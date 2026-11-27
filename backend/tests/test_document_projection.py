"""Real PostgreSQL body projections avoid large sidecars and keep index scopes."""

import json
import uuid
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select

from app.core.models import Document, DocumentParse, DocumentSearchIndex, User
from app.services import knowledge_index as module
from app.services.document_projection import chunk_contents
from app.services.knowledge_index import PUBLIC_BM25_SCOPE, KnowledgeIndexService


@pytest.mark.asyncio
async def test_text_only_projection_and_warm_prepare_do_not_return_parse_sidecars(db, monkeypatch):
    owner, other = uuid.uuid4(), uuid.uuid4()
    private, public, forbidden = (uuid.uuid4() for _ in range(3))
    children = [
        {"content": "第一段", "parent_text": "大型父段" * 20000},
        {"content": "第二段", "section_title": "不会传回的元数据"},
        {"content": "第一段"},
    ]
    async with db() as s:
        s.add_all([User(id=u, username=u.hex, password_hash=uuid.uuid4().hex) for u in (owner, other)])
        await s.flush()
        for identifier, user, visibility in (
            (private, owner, "private"),
            (public, other, "public"),
            (forbidden, other, "private"),
        ):
            s.add(
                Document(
                    id=identifier,
                    owner_id=user,
                    filename="fixture.md",
                    document_type="knowledge",
                    status="ready",
                    visibility=visibility,
                    minio_object_key=identifier.hex,
                )
            )
        await s.flush()
        for identifier in (private, public, forbidden):
            s.add(
                DocumentParse(
                    document_id=identifier,
                    pipeline_version="fixture",
                    text="整篇原文" * 20000,
                    blocks=[{"text": "版面内容" * 20000}],
                    parents=[{"content": "父段" * 20000}],
                    chunks=children,
                )
            )
            s.add(DocumentSearchIndex(document_id=identifier, signature="fixture", status="ready"))
        await s.commit()
        projection = await s.scalar(select(chunk_contents()).where(DocumentParse.document_id == private))
        assert projection == ["第一段", "第二段", "第一段"]
        assert len(json.dumps(projection, ensure_ascii=False).encode()) < 100
    replace = AsyncMock()
    monkeypatch.setattr(module.bm25_service, "replace_owner", replace)
    service = KnowledgeIndexService()
    monkeypatch.setattr(service, "signature", lambda: "fixture")
    statements = []
    engine = db.kw["bind"]

    def record(_, __, statement, *___):
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        async with db() as s:
            assert set(await service.prepare_search(s, owner)) == {str(private), str(public)}
            assert not any(isinstance(value, DocumentParse) for value in s.identity_map.values())
            payloads = {call.args[0]: call.args[1] for call in replace.call_args_list}
            assert payloads[PUBLIC_BM25_SCOPE] == [
                {"document_id": str(public), "document_type": "knowledge", "chunks": projection}
            ]
            assert payloads[str(owner)] == [
                {"document_id": str(private), "document_type": "knowledge", "chunks": projection}
            ]
            assert all(
                "document_parses.text" not in sql
                and "document_parses.parents" not in sql
                and "document_parses.blocks" not in sql
                for sql in statements
            )
            assert sum("jsonb_path_query_array" in sql for sql in statements) == 2
            statements.clear()
            replace.reset_mock()
            await service.prepare_search(s, owner)
            assert all("document_parses" not in sql for sql in statements)
            replace.assert_not_called()
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)


@pytest.mark.asyncio
async def test_index_worker_reads_bodies_only_and_preserves_embedding_order(db, monkeypatch):
    from app.core.config import settings

    owner, identifier = uuid.uuid4(), uuid.uuid4()
    chunks = ["先处理这段", "再处理这一段", "先处理这段"]
    async with db() as s:
        s.add(User(id=owner, username=owner.hex, password_hash=uuid.uuid4().hex))
        await s.flush()
        s.add(
            Document(
                id=identifier,
                owner_id=owner,
                filename="index.md",
                document_type="knowledge",
                status="ready",
                minio_object_key=identifier.hex,
            )
        )
        await s.flush()
        s.add(
            DocumentParse(
                document_id=identifier,
                pipeline_version="fixture",
                text="不应读回的全文" * 10000,
                blocks=[{"text": "不应读回的版面"}],
                parents=[{"content": "不应读回的父段"}],
                chunks=[{"content": text, "parent_text": "重复父段" * 10000} for text in chunks],
            )
        )
        s.add(DocumentSearchIndex(document_id=identifier, signature="fixture", status="pending"))
        await s.commit()
    monkeypatch.setattr(settings, "KNOWLEDGE_PROVIDER", "milvus")
    monkeypatch.setattr(module, "AsyncSessionLocal", db)
    service = KnowledgeIndexService()
    monkeypatch.setattr(service, "signature", lambda: "fixture")
    embed = AsyncMock(return_value=[[1.0, 0.0]] * 3)
    insert = AsyncMock()
    monkeypatch.setattr(module.bailian_service, "embed", embed)
    monkeypatch.setattr(module.milvus_service, "initialize", AsyncMock())
    monkeypatch.setattr(module.milvus_service, "delete_document", AsyncMock())
    monkeypatch.setattr(module.milvus_service, "insert", insert)
    statements = []
    engine = db.kw["bind"]

    def record(_, __, statement, *___):
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        assert await service.process_one(identifier)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)
    embed.assert_awaited_once_with(chunks)
    assert insert.call_args.kwargs["chunks"] == chunks
    assert all(
        "document_parses.text" not in sql
        and "document_parses.blocks" not in sql
        and "document_parses.parents" not in sql
        for sql in statements
    )
    async with db() as s:
        assert (await s.get(DocumentSearchIndex, identifier)).status == "ready"
