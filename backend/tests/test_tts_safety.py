"""TTS regressions. All synthesis is fake; no MLX weights or paid API calls."""
import ast
import asyncio
import io
import time
import uuid
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.mock_interview_api import _speech_for_connection
from app.core.config import settings
from app.core.limits import operation_timeout
from app.services import tts


@pytest.fixture
def wav():
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(24000)
        audio.writeframes(b"\0\0" * 24)
    return buffer.getvalue()


@pytest.fixture(autouse=True)
def isolated_tts(monkeypatch):
    monkeypatch.setattr(tts, "provider", lambda: "mimo")
    tts._AUDIO_CACHE.clear()
    assert not tts._INFLIGHT
    yield
    assert not tts._INFLIGHT
    tts._AUDIO_CACHE.clear()


@pytest.mark.asyncio
async def test_identical_concurrent_requests_and_repeat_only_synthesize_once(monkeypatch, wav):
    calls = []

    async def generate(*args):
        calls.append(args)
        await asyncio.sleep(.01)
        return wav

    monkeypatch.setattr(tts.mimo_tts, "synthesize_mimo", generate)
    results = await asyncio.gather(*(tts.synthesize("同一道题", "冰糖") for _ in range(8)))
    assert results == [wav] * 8
    assert await tts.synthesize("同一道题", "冰糖") == wav
    assert len(calls) == 1
    await tts.synthesize("同一道题", "茉莉")
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_cancelled_listener_does_not_cancel_other_listener(monkeypatch, wav):
    entered, release = asyncio.Event(), asyncio.Event()

    async def generate(*_):
        entered.set()
        await release.wait()
        return wav

    monkeypatch.setattr(tts.mimo_tts, "synthesize_mimo", generate)
    first = asyncio.create_task(tts.synthesize("共享题目", "冰糖"))
    await entered.wait()
    second = asyncio.create_task(tts.synthesize("共享题目", "冰糖"))
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert not second.done()
    release.set()
    assert await second == wav


@pytest.mark.asyncio
async def test_last_listener_cancellation_waits_for_cleanup_and_allows_retry(monkeypatch, wav):
    entered, cleanup, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = 0

    async def generate(*_):
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleanup.set()
                await release.wait()
        return wav

    monkeypatch.setattr(tts.mimo_tts, "synthesize_mimo", generate)
    first = asyncio.create_task(tts.synthesize("重试题目", "冰糖"))
    await entered.wait()
    first.cancel()
    await cleanup.wait()
    second = asyncio.create_task(tts.synthesize("重试题目", "冰糖"))
    await asyncio.sleep(0)
    assert calls == 1  # Do not overlap the old worker's cleanup.
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await second == wav
    assert calls == 2


@pytest.mark.asyncio
async def test_failure_not_cached_and_next_request_can_retry(monkeypatch, wav):
    calls = 0

    async def generate(*_):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise tts.mimo_tts.MimoTtsError("模拟暂时失败")
        return wav

    monkeypatch.setattr(tts.mimo_tts, "synthesize_mimo", generate)
    with pytest.raises(tts.TtsError):
        await tts.synthesize("失败后重试", "冰糖")
    assert await tts.synthesize("失败后重试", "冰糖") == wav
    assert calls == 2


@pytest.mark.asyncio
async def test_disconnect_cancels_unused_synthesis(monkeypatch):
    entered, cleaned = asyncio.Event(), asyncio.Event()

    async def generate(*_):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    async def disconnected():
        await entered.wait()
        return True

    monkeypatch.setattr(tts.mimo_tts, "synthesize_mimo", generate)
    with pytest.raises(HTTPException) as failure:
        await _speech_for_connection(SimpleNamespace(is_disconnected=disconnected), "取消题目", "冰糖")
    assert failure.value.status_code == 499
    assert cleaned.is_set()


def test_ticket_rejects_expiry_tampering_other_text_and_other_practice(monkeypatch):
    owner, practice = uuid.uuid4(), uuid.uuid4()
    monkeypatch.setattr(tts.time, "time", lambda: 1000)
    ticket = tts.issue_ticket(user_id=owner, session_id=practice, text="题目", voice="冰糖")
    assert tts.verify_ticket(ticket, session_id=practice, text="题目") == (str(owner), "冰糖")
    for candidate, target, text in [(ticket + "x", practice, "题目"),
                                    (ticket, uuid.uuid4(), "题目"), (ticket, practice, "其他题目")]:
        with pytest.raises(tts.TtsError):
            tts.verify_ticket(candidate, session_id=target, text=text)
    monkeypatch.setattr(tts.time, "time", lambda: 1001 + settings.TTS_TICKET_TTL)
    with pytest.raises(tts.TtsError):
        tts.verify_ticket(ticket, session_id=practice, text="题目")


def test_speech_deadline_matches_provider_not_answer_deadline(monkeypatch):
    monkeypatch.setattr(settings, "TTS_PROVIDER", "qwen")
    monkeypatch.setattr(settings, "QWEN_TTS_TIMEOUT", 300)
    assert operation_timeout("/api/interview-sessions/demo/speech") == (
        315 + settings.LOCAL_INFERENCE_QUEUE_TIMEOUT + settings.LOCAL_INFERENCE_HANDOFF_TIMEOUT)
    assert operation_timeout("/api/interview-sessions/demo/answers") == settings.MOCK_INTERVIEW_TIMEOUT
    monkeypatch.setattr(settings, "TTS_PROVIDER", "mimo")
    assert operation_timeout("/api/interview-sessions/demo/speech") == settings.MIMO_TTS_TIMEOUT + 15


def test_frontend_public_url_and_ticket_expiry():
    # Exercise the actual function without booting Streamlit or needing login.
    source = Path(__file__).resolve().parents[2] / "frontend/career_ui/mock_interview.py"
    function = next(node for node in ast.parse(source.read_text()).body
                    if isinstance(node, ast.FunctionDef) and node.name == "_speech_url")
    calls = []

    def request(*_, **kwargs):
        calls.append(kwargs)
        return {"path": f"/api/speech?ticket=fake{len(calls)}", "provider": "qwen",
                "expires_at": time.time() + 3600}

    state = {}
    scope = {"st": SimpleNamespace(session_state=state), "time": time, "request_api": request,
             "public_backend_base": lambda: "https://interview.example.com", "BASE": "/api/interview-sessions",
             "APIError": RuntimeError}
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(source), "exec"), scope)  # noqa: S102
    args = ({"id": "demo"}, "题目", {"tts": {"provider": "qwen", "voices": [{"id": "uncle_fu"}]}}, "uncle_fu")
    first = scope["_speech_url"](*args)
    assert first.startswith("https://interview.example.com/api/")
    assert scope["_speech_url"](*args) == first
    assert len(calls) == 1
    state["mock_speech_ticket_demo"]["expires_at"] = time.time() - 1
    assert scope["_speech_url"](*args) != first
    assert len(calls) == 2
