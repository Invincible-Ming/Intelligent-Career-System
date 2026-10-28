"""两阶段检索：先定入选名单，再只为入选条目取原文。"""
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.config import settings
from app.services import knowledge_service as ks
from app.services.ima_service import ima_service


def candidate(media_id: str, *, excerpt: str = "") -> dict:
    content = f"资料标题：{media_id}\n{excerpt}" if excerpt else f"资料标题：{media_id}\n"
    return {"document_id": f"ima:{media_id}", "document_type": "knowledge", "content": content,
            "score": 1.0, "source": "ima",
            "chunk_metadata": {"title": media_id, "evidence": "search_excerpt" if excerpt else "pending",
                               "score_kind": "rank", "shared_knowledge": True,
                               "media_id": media_id, "needs_hydration": not excerpt}}


@pytest.mark.anyio
async def test_search_returns_candidates_without_downloading(monkeypatch):
    async def fake_post(endpoint, body, *, note=False):
        return {"info_list": [{"media_id": "m1", "title": "资料一"}], "is_end": True}

    monkeypatch.setattr(ima_service, "_post", fake_post)
    monkeypatch.setattr(ima_service, "_library_id", lambda: "kb")
    monkeypatch.setattr(ima_service, "_media_content", AsyncMock(side_effect=AssertionError("检索阶段不应下载原文")))
    results = await ima_service.search(query="RAG", owner_id=str(uuid.uuid4()), top_k=3)
    assert results[0]["chunk_metadata"]["needs_hydration"] is True
    assert results[0]["chunk_metadata"]["media_id"] == "m1"


@pytest.mark.anyio
async def test_hydrate_downloads_only_missing_bodies_within_budget(monkeypatch):
    calls = []

    async def fake_media(*, media_id, owner_id, query):
        calls.append(media_id)
        return "正文" * 20

    monkeypatch.setattr(ima_service, "_media_content", fake_media)
    results = await ima_service.hydrate([candidate(f"m{index}") for index in range(5)],
                                        query="RAG", owner_id=str(uuid.uuid4()))
    assert len(calls) == settings.IMA_MAX_SOURCES          # 下载次数受配置限制
    assert len(results) == settings.IMA_MAX_SOURCES        # 超出预算且无正文的条目被丢弃
    assert all(item["chunk_metadata"]["evidence"] == "original_excerpt" for item in results)
    assert all("media_id" not in item["chunk_metadata"] for item in results)


@pytest.mark.anyio
async def test_hydrate_keeps_existing_excerpt_without_downloading(monkeypatch):
    monkeypatch.setattr(ima_service, "_media_content", AsyncMock(side_effect=AssertionError("已有摘要不应再下载")))
    results = await ima_service.hydrate([candidate("m1", excerpt="摘要正文")],
                                        query="RAG", owner_id=str(uuid.uuid4()))
    assert results[0]["chunk_metadata"]["evidence"] == "search_excerpt"
    assert "摘要正文" in results[0]["content"]


@pytest.mark.anyio
async def test_hydrate_drops_items_without_body(monkeypatch):
    monkeypatch.setattr(ima_service, "_media_content", AsyncMock(return_value=""))
    assert await ima_service.hydrate([candidate("m1")], query="RAG", owner_id=str(uuid.uuid4())) == []


@pytest.mark.anyio
async def test_knowledge_service_hydrates_only_selected_candidates(monkeypatch):
    monkeypatch.setattr(settings, "KNOWLEDGE_PROVIDER", "ima")
    session = MagicMock()
    session.execute = AsyncMock(return_value=MagicMock(all=lambda: []))
    monkeypatch.setattr(ks.ima_service, "search", AsyncMock(
        return_value=[candidate("m1"), candidate("m2"), candidate("m3")]))
    seen = {}

    async def fake_hydrate(items, *, query, owner_id):
        seen["ids"] = [item["document_id"] for item in items]
        return items

    monkeypatch.setattr(ks.ima_service, "hydrate", fake_hydrate)
    results = await ks.KnowledgeService().search(session=session, owner_id=uuid.uuid4(), query="RAG", top_k=2)
    assert seen["ids"] == ["ima:m1", "ima:m2"]   # 第 3 条没有入选，不触发原文获取
    assert len(results) == 2


@pytest.mark.anyio
async def test_unhydrated_candidates_are_backfilled_by_local_hits(monkeypatch):
    monkeypatch.setattr(settings, "KNOWLEDGE_PROVIDER", "ima")
    rows = [(uuid.uuid4(), "knowledge", "笔记.md", [{"content": "RAG 检索笔记"}], [])]
    session = MagicMock()
    session.execute = AsyncMock(return_value=MagicMock(all=lambda: rows))
    monkeypatch.setattr(ks.ima_service, "search", AsyncMock(return_value=[candidate("m1")]))
    monkeypatch.setattr(ks.ima_service, "hydrate", AsyncMock(return_value=[]))
    results = await ks.KnowledgeService().search(session=session, owner_id=uuid.uuid4(), query="RAG", top_k=1)
    assert [item["source"] for item in results] == ["local_keyword"]
