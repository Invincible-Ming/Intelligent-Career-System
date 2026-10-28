"""检索正文总预算：命中条数不变，正文按剩余预算均摊并标注截断。"""
import uuid

import pytest

from app.core.config import Settings, settings
from app.services.knowledge_service import KnowledgeService, fit_content_budget


def item(content: str, **metadata) -> dict:
    return {"document_id": "doc", "document_type": "knowledge", "content": content,
            "score": 1.0, "source": "ima", "chunk_metadata": metadata}


def test_results_within_budget_are_untouched():
    results = [item("短正文"), item("另一段正文")]
    fitted = fit_content_budget(results, 12000)
    assert fitted is results or fitted == results
    assert all("truncated" not in (entry["chunk_metadata"] or {}) for entry in fitted)


def test_total_content_never_exceeds_budget():
    results = [item("甲" * 6000) for _ in range(5)]
    fitted = fit_content_budget(results, 12000)
    assert len(fitted) == 5
    assert sum(len(entry["content"]) for entry in fitted) <= 12000
    assert all(entry["chunk_metadata"]["truncated"] for entry in fitted)


def test_short_results_release_budget_to_later_items():
    fitted = fit_content_budget([item("甲" * 100), item("乙" * 5000), item("丙" * 5000)], 6000)
    lengths = [len(entry["content"]) for entry in fitted]
    assert lengths[0] == 100
    assert sum(lengths) <= 6000
    # 第一条只用了 100 字符，余量应让后两条各得约 2950，而不是被均分成 2000。
    assert lengths[1] > 2000 and lengths[2] > 2000


def test_truncation_marker_keeps_existing_metadata():
    fitted = fit_content_budget([item("甲" * 5000, title="简历", evidence="search_excerpt")], 1000)
    metadata = fitted[0]["chunk_metadata"]
    assert metadata == {"title": "简历", "evidence": "search_excerpt", "truncated": True}


def test_empty_results_stay_empty():
    assert fit_content_budget([], 12000) == []


@pytest.mark.anyio
async def test_search_entrypoint_applies_budget(monkeypatch):
    oversized = [item("甲" * 6000) for _ in range(5)]

    async def fake_search(self, **_kwargs):
        return oversized

    monkeypatch.setattr(KnowledgeService, "_search", fake_search)
    results = await KnowledgeService().search(session=None, owner_id=uuid.uuid4(), query="RAG")
    assert len(results) == 5
    assert sum(len(entry["content"]) for entry in results) <= settings.KNOWLEDGE_TOTAL_CONTENT_CHARS


def test_budget_must_fit_chat_context():
    with pytest.raises(ValueError, match="检索正文总预算"):
        Settings(_env_file=None, KNOWLEDGE_TOTAL_CONTENT_CHARS=settings.CHAT_CONTEXT_BUDGET + 1)
