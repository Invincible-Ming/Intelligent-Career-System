"""Streaming document download and HTTP connection release regressions."""
import io
import uuid
import warnings
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from app.agents import workflow
from app.api import api as api_module
from app.services.minio_service import MinioService


class _FakeMinioResponse:
    def __init__(self, payload: bytes, *, headers=None):
        self._buf = io.BytesIO(payload)
        self.headers = headers if headers is not None else {"Content-Length": str(len(payload))}
        self.closed = False
        self.released = False

    def read(self, amt=None):
        return self._buf.read(amt)

    def close(self):
        self.closed = True

    def release_conn(self):
        self.released = True


@pytest.mark.asyncio
async def test_minio_open_stream_reads_in_chunks_and_releases_on_early_close(monkeypatch):
    service = MinioService()
    payload = b"A" * 10 + b"B" * 10 + b"C" * 5
    fake_resp = _FakeMinioResponse(payload)
    monkeypatch.setattr(service.client, "get_object", lambda bucket, key: fake_resp)

    chunks, length = await service.open_stream("u/doc.pdf", chunk_size=10)
    assert length == 25
    first = await anext(chunks)
    assert first == b"A" * 10
    await chunks.aclose()
    assert fake_resp.closed and fake_resp.released

    full_resp = _FakeMinioResponse(payload)
    monkeypatch.setattr(service.client, "get_object", lambda bucket, key: full_resp)
    chunks2, length2 = await service.open_stream("u/doc.pdf", chunk_size=10)
    assert length2 == 25
    collected = b"".join([part async for part in chunks2])
    assert collected == payload
    assert full_resp.closed and full_resp.released


@pytest.mark.asyncio
async def test_download_original_document_returns_streaming_response_and_handles_failure(monkeypatch):
    doc_id = uuid.uuid4()
    user = SimpleNamespace(id=uuid.uuid4())
    doc = SimpleNamespace(id=doc_id, filename="简历.pdf", minio_object_key="k/1.pdf")
    monkeypatch.setattr(api_module, "readable_document", lambda session, d, u: _async_val(doc))

    async def fake_stream(key):
        assert key == "k/1.pdf"
        async def _gen():
            yield b"%PDF-"
            yield b"1.7"
        return _gen(), 8

    monkeypatch.setattr(api_module.minio_service, "open_stream", fake_stream)
    res = await api_module.download_original_document(user, doc_id, session=None)
    assert isinstance(res, StreamingResponse)
    assert res.headers["content-length"] == "8"
    assert res.headers["x-content-type-options"] == "nosniff"
    body = b"".join([chunk async for chunk in res.body_iterator])
    assert body == b"%PDF-1.7"

    async def failing_stream(key):
        raise RuntimeError("minio offline")

    monkeypatch.setattr(api_module.minio_service, "open_stream", failing_stream)
    with pytest.raises(HTTPException) as exc_info:
        await api_module.download_original_document(user, doc_id, session=None)
    assert exc_info.value.status_code == 503


async def _async_val(value):
    return value


def test_match_workflow_builds_without_langgraph_retry_deprecation():
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        workflow.get_match_workflow_builder()
    deprecated = [
        w for w in caught
        if "retry" in str(w.message) and issubclass(w.category, DeprecationWarning)
    ]
    assert not deprecated
