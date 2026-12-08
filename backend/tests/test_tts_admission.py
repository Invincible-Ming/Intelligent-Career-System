"""PostgreSQL integration: isolated schema, removed even on test failure.

Run explicitly: RUN_TTS_DB_TESTS=1 python -m pytest tests/test_tts_admission.py -q
Never creates accounts or leases in the application's public schema.
"""
import asyncio
import base64
import io
import json
import os
import uuid
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import func, select, update

from app.api import mock_interview_api as api
from app.core.config import settings
from app.core.models import LocalInferenceLease, MockInterviewSession, OperationLease, User
from app.security import auth
from app.services import qwen_tts, tts, tts_admission

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv("RUN_TTS_DB_TESTS") != "1", reason="Requires explicit isolated PostgreSQL test opt-in")]




async def owner(factory):
    identifier = uuid.uuid4()
    async with factory() as session:
        await session.execute(User.__table__.insert().values(
            id=identifier, username="test_" + identifier.hex[:20], password_hash=uuid.uuid4().hex,
            is_active=True, is_admin=False))
        await session.commit()
    return identifier


async def lease_counts(factory):
    async with factory() as session:
        operations = await session.scalar(select(func.count()).select_from(OperationLease))
        speech = await session.scalar(select(func.count()).select_from(LocalInferenceLease))
    return operations, speech


async def test_replay_request_limit_is_enforced_and_failed_admission_leaks_no_leases(db, monkeypatch):
    who = await owner(db)
    monkeypatch.setattr(settings, "TTS_REQUESTS_PER_MINUTE", 2)
    for _ in range(2):
        async with tts_admission.speech_admission(who):
            assert await lease_counts(db) == (1, 1)
    with pytest.raises(HTTPException) as failure:
        async with tts_admission.speech_admission(who):
            pytest.fail("Third replay must be rejected")
    assert failure.value.status_code == 429
    assert failure.value.headers["Retry-After"]
    assert await lease_counts(db) == (0, 0)


async def test_user_limit_is_shared_with_other_heavy_operations(db):
    who = await owner(db)
    async with db() as session:
        session.add(OperationLease(owner_id=who, expires_at=datetime.now(UTC) + timedelta(minutes=1)))
        await session.commit()
    async with tts_admission.speech_admission(who):
        with pytest.raises(HTTPException) as failure:
            async with tts_admission.speech_admission(who):
                pytest.fail("Existing heavy operation must count toward concurrency")
        assert failure.value.status_code == 429
    assert await lease_counts(db) == (1, 0)


async def test_parallel_global_admission_never_exceeds_slots_and_cancellation_releases(db):
    owners = [await owner(db) for _ in range(6)]
    attempted, release = asyncio.Event(), asyncio.Event()
    outcomes = []

    async def request(who):
        try:
            async with tts_admission.speech_admission(who):
                outcomes.append(200)
                if len(outcomes) == 6:
                    attempted.set()
                await release.wait()
        except HTTPException as failure:
            outcomes.append(failure.status_code)
            if len(outcomes) == 6:
                attempted.set()

    tasks = [asyncio.create_task(request(who)) for who in owners]
    try:
        await asyncio.wait_for(attempted.wait(), 10)
        assert outcomes.count(200) == 2
        assert outcomes.count(429) == 4
        assert await lease_counts(db) == (2, 2)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert await lease_counts(db) == (0, 0)


async def test_speech_api_requires_valid_owned_ticket_and_active_owner(db, monkeypatch):
    who = await owner(db)
    practice = uuid.uuid4()
    async with db() as session:
        session.add(MockInterviewSession(id=practice, owner_id=who, title="测试练习",
                                        questions=[], turns=[], status="active", version=0))
        await session.commit()
    app = FastAPI()
    app.include_router(api.router, prefix="/api")
    app.dependency_overrides[auth.operation_user] = lambda: SimpleNamespace(id=who)
    monkeypatch.setattr(tts, "provider", lambda: "mimo")
    calls = []

    async def fake_audio(*args):
        calls.append(args)
        return b"fake-audio-for-api-contract"

    monkeypatch.setattr(tts, "synthesize", fake_audio)
    async with asyncio.timeout(10), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/api/interview-sessions/{practice}/speech-ticket",
                                     json={"text": "面试题", "voice": "冰糖"})
        assert response.status_code == 200
        assert response.json()["expires_at"] > datetime.now(UTC).timestamp()
        url = response.json()["path"]
        assert (await client.post(url, json={"text": "面试题"})).status_code == 200
        assert (await client.post(url, json={"text": "偷换文本"})).status_code == 401
        assert (await client.post(url.replace(str(practice), str(uuid.uuid4())),
                                  json={"text": "面试题"})).status_code == 401
        assert (await client.post(url + "x", json={"text": "面试题"})).status_code == 401
        async with db() as session:
            await session.execute(update(User).where(User.id == who).values(is_active=False))
            await session.commit()
        assert (await client.post(url, json={"text": "面试题"})).status_code == 404
    assert len(calls) == 1
    assert await lease_counts(db) == (0, 0)


async def test_voice_preview_uses_admission_and_only_accepts_a_preset(db, monkeypatch):
    who = await owner(db)
    app = FastAPI()
    app.include_router(api.router, prefix="/api")
    monkeypatch.setattr(tts, "provider", lambda: "qwen")
    calls = []

    async def fake_audio(text, voice):
        assert await lease_counts(db) == (1, 1)
        calls.append((text, voice))
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as audio:
            audio.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
            audio.writeframes(b"\x01\x00" * 100)
        return buffer.getvalue()

    async def fake_stream(text, voice):
        yield await fake_audio(text, voice)

    def unexpected_asr_prewarm(_):
        pytest.fail("Voice preview must not prepare the microphone transcription model")

    monkeypatch.setattr(tts, "synthesize", fake_audio)
    monkeypatch.setattr(tts, "stream", fake_stream)
    monkeypatch.setattr(api.asr_resident, "prepare_after_tts", unexpected_asr_prewarm)
    path = "/api/interview-sessions/voice-preview"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post(path, json={"voice": "vivian"})).status_code == 401
        app.dependency_overrides[auth.operation_user] = lambda: SimpleNamespace(id=who)
        assert (await client.post(path, json={"voice": "unknown"})).status_code == 422
        assert (await client.post(path, json={"voice": "serena", "text": "arbitrary"})).status_code == 422
        response = await client.post(path, json={"voice": "serena"})
        assert response.status_code == 200
        assert response.headers["content-type"] == "audio/wav"
        assert response.content.startswith(b"RIFF")
        response = await client.post(path, json={"voice": "vivian"}, headers={"Accept": "application/x-ndjson"})
        assert response.status_code == 200
        assert [json.loads(line)["type"] for line in response.text.splitlines()] == ["start", "audio", "done"]
    assert [voice for _, voice in calls] == ["serena", "vivian"]
    assert calls[0][0] == calls[1][0]
    assert await lease_counts(db) == (0, 0)


@pytest.mark.parametrize("low_memory", [True, False])
async def test_native_worker_receives_memory_mode_and_returns_valid_wav(db, monkeypatch, low_memory):
    monkeypatch.setattr(settings, "TTS_RESIDENT_ENABLED", False)
    monkeypatch.setattr(settings, "QWEN_TTS_LOW_MEMORY", low_memory)
    commands = []

    async def launch(*command, **_):
        commands.append(command)

        class Process:
            returncode = 0

            async def communicate(self):
                with wave.open(command[command.index("--output") + 1], "wb") as audio:
                    audio.setnchannels(1)
                    audio.setsampwidth(2)
                    audio.setframerate(24000)
                    audio.writeframes(b"\0\0" * 24)
                return b"{}", None

        return Process()

    monkeypatch.setattr(qwen_tts, "availability", lambda: {"available": True, "model": "mock-tts"})
    monkeypatch.setattr(qwen_tts.asyncio, "create_subprocess_exec", launch)
    wav = await qwen_tts.synthesize_local("测试题目", "serena")
    command = commands[0]
    assert command[command.index("--memory-mode") + 1] == ("optimized" if low_memory else "standard")
    assert float(command[command.index("--streaming-interval") + 1]) == settings.QWEN_TTS_STREAMING_INTERVAL
    assert command[command.index("--voice") + 1] == "serena"
    assert wav.startswith(b"RIFF")
    assert await lease_counts(db) == (0, 0)


@pytest.mark.parametrize("interruption", ["cancel", "timeout"])
async def test_native_worker_interruption_reaps_child_and_releases_lease(db, monkeypatch, interruption):
    monkeypatch.setattr(settings, "TTS_RESIDENT_ENABLED", False)
    if interruption == "timeout":
        monkeypatch.setattr(settings, "QWEN_TTS_TIMEOUT", .05)
    started = asyncio.Event()

    class Process:
        returncode = None
        reaped = False

        async def communicate(self):
            started.set()
            await asyncio.Event().wait()

        def kill(self):
            self.returncode = -9

        async def wait(self):
            self.reaped = True
            return self.returncode

    process = Process()

    async def launch(*_, **kwargs):
        assert not any(key.endswith("API_KEY") for key in kwargs["env"])
        return process

    monkeypatch.setattr(qwen_tts, "availability", lambda: {"available": True, "model": "mock-tts"})
    monkeypatch.setattr(qwen_tts.asyncio, "create_subprocess_exec", launch)
    task = asyncio.create_task(qwen_tts.synthesize_local("测试题目", "uncle_fu"))
    await asyncio.wait_for(started.wait(), 5)
    if interruption == "cancel":
        task.cancel()
    with pytest.raises(asyncio.CancelledError if interruption == "cancel" else qwen_tts.QwenTtsError):
        await task
    assert process.returncode == -9 and process.reaped
    assert await lease_counts(db) == (0, 0)


async def test_stream_route_keeps_admission_and_checks_ticket_before_streaming(db, monkeypatch):
    who, practice = await owner(db), uuid.uuid4()
    async with db() as session:
        session.add(MockInterviewSession(id=practice, owner_id=who, title='测试',
                                        questions=[], turns=[], status='active', version=0))
        await session.commit()
    app = FastAPI()
    app.include_router(api.router, prefix='/api')
    monkeypatch.setattr(tts, 'provider', lambda: 'qwen')
    observations = []
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as wavefile:
        wavefile.setnchannels(1)
        wavefile.setsampwidth(2)
        wavefile.setframerate(24000)
        wavefile.writeframes(b'\0\0' * 24)

    async def chunks(*_):
        observations.append(await lease_counts(db))
        yield buffer.getvalue()

    monkeypatch.setattr(tts, 'stream', chunks)
    ticket = tts.issue_ticket(user_id=who, session_id=practice, text='题目', voice='uncle_fu')
    url = f'/api/interview-sessions/{practice}/speech?ticket={ticket}'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        response = await client.post(url, headers={'accept': 'application/x-ndjson'}, json={'text': '题目'})
        assert response.status_code == 200
        assert response.headers['x-accel-buffering'] == 'no'
        assert [json.loads(line)['type'] for line in response.text.splitlines()] == ['start', 'audio', 'done']
        assert observations == [(1, 1)]
        assert await lease_counts(db) == (0, 0)
        response = await client.post(url, headers={'accept': 'application/x-ndjson;version=2'}, json={'text': '题目'})
        events = [json.loads(line) for line in response.text.splitlines()]
        assert events[0]['version'] == 2
        assert events[1]['seq'] == 0 and events[1]['offset'] == 0
        assert events[-1] == {'type': 'done', 'chunks': 1, 'samples': 24}
        assert observations == [(1, 1), (1, 1)]
        assert await lease_counts(db) == (0, 0)
        response = await client.post(url, headers={'accept': 'application/x-ndjson'}, json={'text': '偷换题目'})
        assert response.status_code == 401
        # Admission rejects before HTTP 200 streaming headers are sent.
        async with tts_admission.speech_admission(who), tts_admission.speech_admission(who):
            response = await client.post(url, headers={'accept': 'application/x-ndjson'}, json={'text': '题目'})
            assert response.status_code == 429
    assert await lease_counts(db) == (0, 0)


async def test_worker_stream_chunk_is_delivered_before_process_exit(db, monkeypatch):
    monkeypatch.setattr(settings, "TTS_RESIDENT_ENABLED", False)
    entered, release = asyncio.Event(), asyncio.Event()
    observed = []
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(24000)
        output.writeframes(b'\0\0' * 24)
    audio = buffer.getvalue()

    class Process:
        returncode = None
        stdout = asyncio.StreamReader()

        async def wait(self):
            await release.wait()
            self.returncode = 0

        def kill(self):
            self.returncode = -9
            release.set()

    process = Process()

    async def launch(*command, **kwargs):
        assert '--stream-events' in command
        await asyncio.to_thread(Path(command[command.index('--output') + 1]).write_bytes, audio)
        process.stdout.feed_data((json.dumps({'type': 'audio', 'sample_rate': 24000,
            'pcm': base64.b64encode(b'\0\0' * 24).decode()}) + '\n').encode())
        process.stdout.feed_eof()
        return process

    async def on_chunk(chunk):
        observed.append(chunk)
        entered.set()

    monkeypatch.setattr(qwen_tts, "availability", lambda: {"available": True, "model": "mock-tts"})
    monkeypatch.setattr(qwen_tts.asyncio, 'create_subprocess_exec', launch)
    task = asyncio.create_task(qwen_tts.synthesize_local('题目', 'uncle_fu', on_chunk=on_chunk))
    await asyncio.wait_for(entered.wait(), 5)
    assert observed == [audio] and not task.done()
    release.set()
    assert await task == audio
    assert await lease_counts(db) == (0, 0)
