import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api import api
from app.core.database import get_db
from app.core.schemas import PastedDocumentCreate
from app.security.auth import operation_user
from app.services.document_chunking import build_chunk_layout
from app.services.document_paste import preview_paste
from app.services.document_pipeline import parse_non_pdf
from app.services.document_service import document_chunk_options


@pytest.mark.parametrize(("content", "kind"), [
    ("## 岗位职责\n设计检索流程。\n\n## 任职要求\n熟悉 Python。", "job_description"),
    ("教育背景\n本科\n\n项目经历\n实现了检索系统", "resume"),
    ("整理一下面试中问到的检索问题和自己的复盘。", "knowledge"),
])
def test_paste_infers_conservatively(content, kind):
    result = preview_paste(PastedDocumentCreate(content=content))
    assert result["document_type"] == kind
    assert result["chunks"]
    if kind == "job_description":
        assert [chunk["section_title"] for chunk in result["chunks"]] == ["岗位职责", "任职要求"]


@pytest.mark.asyncio
async def test_preview_has_no_upload_and_saved_text_matches_its_chunks(monkeypatch):
    owner = SimpleNamespace(id=uuid.uuid4())
    storage = object()
    upload = AsyncMock(return_value=(SimpleNamespace(
        id=uuid.uuid4(), filename="资料.md", document_type="job_description",
        status="ready", chunk_count=1,
    ), False))
    monkeypatch.setattr(api.document_service, "upload_markdown", upload)
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[operation_user] = lambda: owner
    app.dependency_overrides[get_db] = lambda: storage
    text = {"content": "## 岗位职责\n负责 RAG。\n\n## 任职要求\n熟悉 Python。",
            "company_name": "示例公司", "job_title": "算法工程师"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        preview = await client.post("/documents/paste/preview", json=text)
        assert preview.status_code == 200
        upload.assert_not_called()
        result = preview.json()
        saved = await client.post("/documents/paste", json={**text, "document_type": result["document_type"]})
        assert saved.status_code == 200
    call = upload.await_args.kwargs
    assert call["owner_id"] == owner.id and call["filename"] == "示例公司 - 算法工程师.md"
    blocks = parse_non_pdf(call["text"].encode(), ".md")
    stored = build_chunk_layout(blocks, **document_chunk_options(call["document_type"], ".md"))
    assert [chunk["content"] for chunk in result["chunks"]] == [chunk["content"] for chunk in stored.chunks]
