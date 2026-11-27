"""300 ms ingress, rolling preview and session fences; no model/API charges."""
import asyncio
import io
import os
import uuid
import wave
from types import SimpleNamespace

import pytest
from fastapi import WebSocketDisconnect

from app.core.config import settings
from app.services import live_asr as live


def pcm(seconds=.3):
    return b'\x00\x20' * int(16000 * seconds)


def test_ticket_is_bound_to_practice_and_signature():
    identifier = uuid.uuid4()
    ticket, _ = live.issue_ticket(uuid.uuid4(), identifier, 2, 'a' * 64)
    assert live.verify_ticket(ticket, identifier)['version'] == 2
    for value, target in ((ticket + 'x', identifier), (ticket, uuid.uuid4())):
        with pytest.raises(ValueError):
            live.verify_ticket(value, target)


def test_buffer_is_bounded_and_advances_past_silence():
    audio = live.CaptionBuffer()
    for _ in range(27):
        audio.append(b'\0' * 9600)
    assert audio.snapshot() is None
    assert audio.offset > 0
    for _ in range(4):
        audio.append(pcm())
    snapshot = audio.snapshot()
    assert snapshot is not None
    with wave.open(io.BytesIO(snapshot[0])) as wav:
        assert wav.getframerate() == 16000
    with pytest.raises(ValueError):
        audio.append(b'\0')
    with pytest.raises(ValueError):
        audio.append(b'\0' * 32002)
    assert live.merge_text('我们使用LangGraph', 'LangGraph管理流程') == '我们使用LangGraph管理流程'


@pytest.mark.asyncio
async def test_audio_is_coalesced_while_decode_runs_and_end_preserves_model(monkeypatch):
    incoming, outgoing = asyncio.Queue(), asyncio.Queue()
    released, started = asyncio.Event(), asyncio.Event()
    calls = []

    async def authorized(_):
        return True

    async def transcribe(data):
        with wave.open(io.BytesIO(data)) as wav:
            duration = wav.getnframes() / wav.getframerate()
        calls.append(duration)
        started.set()
        await released.wait()
        return {'text': f'当前识别{duration}秒'}

    monkeypatch.setattr(live, 'authorized', authorized)
    monkeypatch.setattr(live.local_asr, 'transcribe', transcribe)
    socket = SimpleNamespace(receive=incoming.get, send_json=outgoing.put)
    task = asyncio.create_task(live.run_socket(socket, {}))
    assert (await outgoing.get())['packet_ms'] == 300
    for _ in range(4):
        await incoming.put({'type':'websocket.receive', 'bytes':pcm()})
    await asyncio.wait_for(started.wait(), 2)
    for _ in range(12):
        await incoming.put({'type':'websocket.receive', 'bytes':pcm()})
    await asyncio.sleep(.02)
    assert len(calls) == 1
    released.set()
    assert (await asyncio.wait_for(outgoing.get(), 2))['type'] == 'partial'
    assert (await asyncio.wait_for(outgoing.get(), 2))['type'] == 'partial'
    assert calls == [1.2, 4.8]
    await incoming.put({'type':'websocket.receive', 'text':'{"type":"end"}'})
    assert (await asyncio.wait_for(outgoing.get(), 2))['type'] == 'ended'
    await task


@pytest.mark.asyncio
async def test_disconnect_cancels_running_preview(monkeypatch):
    incoming, outgoing = asyncio.Queue(), asyncio.Queue()
    started, closed = asyncio.Event(), asyncio.Event()

    async def authorized(_):
        return True

    async def transcribe(_):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(live, 'authorized', authorized)
    monkeypatch.setattr(live.local_asr, 'transcribe', transcribe)
    task = asyncio.create_task(live.run_socket(SimpleNamespace(receive=incoming.get, send_json=outgoing.put), {}))
    for _ in range(4):
        await incoming.put({'type':'websocket.receive', 'bytes':pcm()})
    await asyncio.wait_for(started.wait(), 2)
    await incoming.put({'type':'websocket.disconnect'})
    with pytest.raises(WebSocketDisconnect):
        await task
    assert closed.is_set()


@pytest.mark.asyncio
async def test_unfinished_first_word_waits_for_more_audio_instead_of_failing(monkeypatch):
    from fastapi import HTTPException

    incoming, outgoing = asyncio.Queue(), asyncio.Queue()
    started = asyncio.Event()
    calls = []

    async def authorized(_):
        return True

    async def transcribe(_):
        calls.append(1)
        if len(calls) == 1:
            started.set()
            raise HTTPException(422, '没有识别到有效语音')
        return {'text': '我负责了项目的检索模块'}

    monkeypatch.setattr(live, 'authorized', authorized)
    monkeypatch.setattr(live.local_asr, 'transcribe', transcribe)
    task = asyncio.create_task(live.run_socket(SimpleNamespace(receive=incoming.get, send_json=outgoing.put), {}))
    assert (await outgoing.get())['type'] == 'ready'
    for _ in range(4):
        await incoming.put({'type': 'websocket.receive', 'bytes': pcm()})
    await asyncio.wait_for(started.wait(), 2)
    await incoming.put({'type': 'websocket.receive', 'bytes': pcm()})
    assert (await asyncio.wait_for(outgoing.get(), 2))['text'] == '我负责了项目的检索模块'
    await incoming.put({'type': 'websocket.receive', 'text': '{"type":"end"}'})
    assert (await outgoing.get())['type'] == 'ended'
    await task


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv('RUN_TTS_DB_TESTS') != '1', reason='Isolated database opt-in')
async def test_connection_claims_are_per_user_globally_bounded_and_fenced(db, monkeypatch):
    monkeypatch.setattr(live, 'AsyncSessionLocal', db)
    monkeypatch.setattr(settings, 'ASR_LIVE_MAX_SESSIONS', 2)
    first, second, third = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    token = uuid.uuid4()
    assert await live.claim(first, token)
    assert not await live.claim(first, uuid.uuid4())
    assert await live.claim(second, token)
    assert not await live.claim(third, token)
    await live.release(first, uuid.uuid4())
    assert not await live.claim(third, token)
    await live.release(first, token)
    assert await live.claim(third, token)
    await live.release(second, token)
    await live.release(third, token)


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv('RUN_TTS_DB_TESTS') != '1', reason='Isolated database opt-in')
async def test_ticket_requires_login_ownership_version_and_current_auth_session(db, monkeypatch):
    from datetime import UTC, datetime, timedelta

    import httpx
    from fastapi import FastAPI
    from sqlalchemy import delete

    from app.api import mock_interview_api as api
    from app.core.database import get_db
    from app.core.models import AuthSession, MockInterviewSession, User
    from app.security.auth import token_hash

    owner, other, identifier = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    token, other_token = uuid.uuid4().hex, uuid.uuid4().hex
    async with db() as session:
        for who, access in ((owner, token), (other, other_token)):
            await session.execute(User.__table__.insert().values(
                id=who, username='live_' + who.hex[:20], password_hash=uuid.uuid4().hex,
                is_active=True, is_admin=False))
            session.add(AuthSession(user_id=who, token_hash=token_hash(access),
                                   expires_at=datetime.now(UTC) + timedelta(minutes=5)))
        session.add(MockInterviewSession(id=identifier, owner_id=owner, title='测试',
                                        questions=[], turns=[], status='active', version=0))
        await session.commit()
    monkeypatch.setattr(live, 'AsyncSessionLocal', db)
    monkeypatch.setattr(live, 'available', lambda: True)

    async def database():
        async with db() as session:
            yield session

    app = FastAPI()
    app.include_router(api.router, prefix='/api')
    app.dependency_overrides[get_db] = database
    path = f'/api/interview-sessions/{identifier}/live-ticket'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        assert (await client.post(path, json={'version': 0})).status_code == 401
        assert (await client.post(path, json={'version': 0},
                                  headers={'Authorization': 'Bearer ' + other_token})).status_code == 404
        assert (await client.post(path, json={'version': 1},
                                  headers={'Authorization': 'Bearer ' + token})).status_code == 409
        response = await client.post(path, json={'version': 0}, headers={'Authorization': 'Bearer ' + token})
        assert response.status_code == 200
        ticket = response.json()['path'].split('?ticket=')[1]
        assert token not in ticket
    body = live.verify_ticket(ticket, identifier)
    assert await live.authorized(body)
    async with db() as session:
        await session.execute(delete(AuthSession).where(AuthSession.token_hash == token_hash(token)))
        await session.commit()
    assert not await live.authorized(body)
