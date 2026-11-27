"""Real PostgreSQL JSONB projection: bounded windows, layout compatibility and ACL."""

import hashlib
import json
import uuid

import pytest

from app.core.models import Document, DocumentParse, User
from app.services import chunk_context
from app.services.chunk_context import enrich_results, parent_window, projection_statement


@pytest.mark.asyncio
async def test_projection_matches_old_window_and_does_not_return_unrelated_blocks(db, monkeypatch):
    monkeypatch.setattr(chunk_context, "AsyncSessionLocal", db)
    owner, other, doc, foreign = (uuid.uuid4() for _ in range(4))
    parent = "父段上下文。" * 3500
    body = parent[6000:6500]
    text = "章节：测试\n" + body
    digest = hashlib.sha256(text.encode()).hexdigest()
    child = {
        "content": text,
        "content_hash": digest,
        "parent_id": "0",
        "parent_start": 6000,
        "parent_end": 6500,
        "page_start": 3,
    }
    chunks = [
        {"content": "无关片段" + str(i), "content_hash": hashlib.sha256(str(i).encode()).hexdigest(), "parent_id": "1"}
        for i in range(500)
    ] + [child]
    async with db() as s:
        s.add_all([User(id=i, username=i.hex[:20], password_hash=uuid.uuid4().hex) for i in (owner, other)])
        await s.flush()
        s.add_all(
            [
                Document(
                    id=i,
                    owner_id=u,
                    filename="fixture.md",
                    document_type="knowledge",
                    visibility="private",
                    status="ready",
                    minio_object_key=i.hex,
                )
                for i, u in ((doc, owner), (foreign, other))
            ]
        )
        await s.flush()
        for i in (doc, foreign):
            s.add(
                DocumentParse(
                    document_id=i,
                    pipeline_version="fixture",
                    text=parent,
                    blocks=[],
                    chunks=chunks,
                    parents=[
                        {"parent_id": "0", "content": parent},
                        {"parent_id": "1", "content": "不应返回的父段" * 3000},
                    ],
                )
            )
        await s.commit()
    hits = [
        {"document_id": str(doc), "content": text, "chunk_metadata": {"score_kind": "qwen"}},
        {"document_id": str(foreign), "content": text},
    ]
    result = await enrich_results(hits, owner_id=str(owner))
    assert result[0]["parent_context"] == parent_window(parent, child)
    assert len(result[0]["parent_context"]) <= 2400
    assert result[0]["chunk_metadata"]["score_kind"] == "qwen"
    assert result[0]["chunk_metadata"]["parent_context_start"] == 5050
    assert "parent_context" not in result[1] and "chunk_metadata" not in result[1]
    async with db() as s:
        projected = (await s.execute(projection_statement([(doc, digest)], str(owner)))).all()
    payload = json.dumps([dict(row._mapping) for row in projected], ensure_ascii=False, default=str)
    assert "不应返回的父段" not in payload and "无关片段" not in payload
    assert len(payload.encode()) < 10000
    assert "content" not in projected[0].metadata


@pytest.mark.asyncio
async def test_projection_handles_inline_parents_and_hash_misses_without_extra_reads(db, monkeypatch):
    monkeypatch.setattr(chunk_context, "AsyncSessionLocal", db)
    owner, doc = uuid.uuid4(), uuid.uuid4()
    content = "原始子片段。"
    digest = hashlib.sha256(content.encode()).hexdigest()
    async with db() as s:
        s.add(User(id=owner, username=owner.hex[:20], password_hash=uuid.uuid4().hex))
        await s.flush()
        s.add(
            Document(
                id=doc,
                owner_id=owner,
                filename="legacy.md",
                document_type="knowledge",
                status="ready",
                minio_object_key=doc.hex,
            )
        )
        await s.flush()
        s.add(
            DocumentParse(
                document_id=doc,
                pipeline_version="fixture",
                text=content,
                blocks=[],
                parents=[],
                chunks=[
                    {
                        "content": content,
                        "content_hash": digest,
                        "parent_text": "前文。" + content + "后文。",
                        "parent_id": "legacy",
                    }
                ],
            )
        )
        await s.commit()
    result = await enrich_results([{"document_id": str(doc), "content": content}], owner_id=owner)
    assert result[0]["parent_context"] == "前文。" + content + "后文。"
    assert "parent_text" not in result[0]["chunk_metadata"]
    unknown = [{"document_id": str(doc), "content": "旧向量片段"}]
    assert await enrich_results(unknown, owner_id=owner) == unknown
    assert await enrich_results([], owner_id=owner) == []
