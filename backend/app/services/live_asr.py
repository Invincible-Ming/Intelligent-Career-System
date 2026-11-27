"""Bounded rolling-window live captions. Final answers still use full WAV ASR.

Each socket owns its PCM/text only; every decode uses the existing shared ASR
process and global inference lease. A signal coalesces pending audio, never an
unbounded queue of inference jobs. Captions are provisional, not grading input.
"""
from __future__ import annotations

import array
import asyncio
import base64
import hashlib
import hmac
import io
import json
import sys
import time
import uuid
import wave
from datetime import UTC, datetime, timedelta

import anyio
from fastapi import HTTPException, WebSocket, WebSocketDisconnect
from sqlalchemy import delete, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.models import AuthSession, LocalInferenceLease, MockInterviewSession, User
from app.security.auth import consume_limits
from app.services import asr_resident, local_asr

RATE = 16000


def available():
    return settings.ASR_LIVE_ENABLED and asr_resident.available() and local_asr.availability()['available']


def _key():
    secret = settings.TTS_TICKET_SECRET or settings.DATABASE_URL
    return hashlib.sha256(b'career-live-asr-v1\0' + secret.encode()).digest()


def issue_ticket(owner, identifier, version, session_hash):
    expires = int(time.time()) + 600
    body = {'owner': str(owner), 'practice': str(identifier), 'version': version,
            'session': session_hash, 'expires': expires}
    encoded = base64.urlsafe_b64encode(json.dumps(body, separators=(',', ':')).encode()).decode().rstrip('=')
    signature = hmac.new(_key(), encoded.encode(), hashlib.sha256).hexdigest()
    return encoded + '.' + signature, expires


def verify_ticket(ticket, identifier):
    try:
        if not ticket or len(ticket) > 2048:
            raise ValueError()
        encoded, signature = ticket.split('.')
        expected = hmac.new(_key(), encoded.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError()
        body = json.loads(base64.urlsafe_b64decode(encoded + '=' * (-len(encoded) % 4)))
        if (body['practice'] != str(identifier) or not time.time() < body['expires'] <= time.time() + 601
                or not isinstance(body['version'], int) or not 0 <= body['version'] <= 15
                or len(body['session']) != 64):
            raise ValueError()
        uuid.UUID(body['owner'])
        return body
    except (ValueError, KeyError, TypeError, UnicodeError):
        raise ValueError('实时字幕凭证无效或已过期') from None


async def authorized(body):
    async with AsyncSessionLocal() as db:
        return await db.scalar(select(MockInterviewSession.id).join(
            User, User.id == MockInterviewSession.owner_id).join(AuthSession, AuthSession.user_id == User.id).where(
            MockInterviewSession.id == uuid.UUID(body['practice']), User.id == uuid.UUID(body['owner']),
            User.is_active.is_(True), AuthSession.token_hash == body['session'], AuthSession.expires_at > func.now(),
            MockInterviewSession.status == 'active', MockInterviewSession.version == body['version'],
            or_(MockInterviewSession.lease_until.is_(None), MockInterviewSession.lease_until <= func.now()),
        )) is not None


def resource(owner):
    # String(32) in the existing lease table; namespace separate from local-mlx.
    return 'live:' + hashlib.sha256(('asr-live:' + str(owner)).encode()).hexdigest()[:27]


async def claim(owner, token):
    async with AsyncSessionLocal() as db:
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('asr-live-admission', 0))"))
        await db.execute(delete(LocalInferenceLease).where(
            LocalInferenceLease.resource.like('live:%'), LocalInferenceLease.expires_at <= func.now()))
        active = await db.scalar(select(func.count()).select_from(LocalInferenceLease).where(
            LocalInferenceLease.resource.like('live:%'), LocalInferenceLease.expires_at > func.now()))
        if active >= settings.ASR_LIVE_MAX_SESSIONS:
            return False
        expiry = datetime.now(UTC) + timedelta(seconds=settings.ASR_MAX_AUDIO_SECONDS + 45)
        statement = insert(LocalInferenceLease).values(resource=resource(owner), token=token, expires_at=expiry)
        statement = statement.on_conflict_do_update(index_elements=[LocalInferenceLease.resource],
            set_={'token': token, 'expires_at': expiry}, where=LocalInferenceLease.expires_at <= func.now())
        result = (await db.execute(statement.returning(LocalInferenceLease.token))).scalar_one_or_none()
        await db.commit()
        return result is not None


async def release(owner, token):
    async with AsyncSessionLocal() as db:
        await db.execute(delete(LocalInferenceLease).where(
            LocalInferenceLease.resource == resource(owner), LocalInferenceLease.token == token))
        await db.commit()


def merge_text(prefix, suffix):
    if not prefix:
        return suffix
    # Overlap is for preview only. The full final transcription corrects it.
    for size in range(min(len(prefix), len(suffix), 200), 0, -1):
        if prefix[-size:] == suffix[:size]:
            return prefix + suffix[size:]
    return prefix + suffix


class CaptionBuffer:
    def __init__(self):
        self.pcm = bytearray()
        self.offset = 0
        self.confirmed = ''
        self.minimum = int(settings.ASR_LIVE_MIN_AUDIO_SECONDS * RATE) * 2
        self.window = int(settings.ASR_LIVE_WINDOW_SECONDS * RATE) * 2
        self.overlap = RATE * 2  # one second at window boundaries

    def append(self, data):
        if not data or len(data) % 2 or len(data) > RATE * 2:
            raise ValueError('音频片段格式或大小无效')
        if len(self.pcm) + len(data) > min(settings.ASR_MAX_AUDIO_SECONDS * RATE * 2,
                                         settings.ASR_MAX_UPLOAD_MB * 1024**2):
            raise ValueError('录音已达到时长或大小上限')
        self.pcm.extend(data)

    def snapshot(self):
        if len(self.pcm) - self.offset < self.minimum:
            return None
        end = min(len(self.pcm), self.offset + self.window)
        data = self.pcm[self.offset:end]
        samples = array.array('h', data)
        if sys.byteorder != 'little':
            samples.byteswap()
        if sum(value * value for value in samples) / len(samples) < (32768 * .008) ** 2:
            if end - self.offset >= self.window:
                self.offset = end - self.overlap
            return None  # Avoid hallucinating text from silence.
        output = io.BytesIO()
        with wave.open(output, 'wb') as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(RATE)
            wav.writeframes(data)
        return output.getvalue(), end, end - self.offset >= self.window

    def accept(self, text, end, full):
        result = merge_text(self.confirmed, text)[:6000]
        if full:
            self.confirmed = result
            self.offset = end - self.overlap
        return result


async def run_socket(websocket, body):
    audio = CaptionBuffer()
    changed, ended = asyncio.Event(), asyncio.Event()
    sequence = 0

    async def decode():
        nonlocal sequence
        previous_end, previous_text = 0, ''
        while not ended.is_set():
            await changed.wait()
            changed.clear()
            if ended.is_set():
                return
            snapshot = audio.snapshot()
            if snapshot is None or snapshot[1] == previous_end:
                continue
            if not await authorized(body):
                raise ValueError('登录或面试状态已变化，请重新进入面试')
            wav, end, full = snapshot
            began = time.monotonic()
            # Includes global queue time: live previews must not wait indefinitely.
            try:
                async with asyncio.timeout(settings.ASR_LIVE_DECODE_TIMEOUT):
                    result = await local_asr.transcribe(wav)
            except HTTPException as exc:
                if exc.status_code != 422:
                    raise
                # A short, unfinished word can legitimately produce no text.
                # Keep recording and wait for more audio instead of disabling
                # captions for the rest of the answer.
                previous_end = end
                await asyncio.sleep(settings.ASR_LIVE_PACKET_MS / 1000)
                if len(audio.pcm) > previous_end:
                    changed.set()
                continue
            previous_end = end
            text = audio.accept(result['text'], end, full)
            if ended.is_set():
                return
            if text != previous_text:
                sequence += 1
                await websocket.send_json({'type': 'partial', 'text': text, 'seq': sequence,
                    'audio_seconds': end / (RATE * 2),
                    'decode_ms': round((time.monotonic() - began) * 1000)})
                previous_text = text
            # 300 ms target cadence; a running decode always finishes first.
            await asyncio.sleep(settings.ASR_LIVE_PACKET_MS / 1000)
            if len(audio.pcm) > previous_end:
                changed.set()

    async def receive():
        last_check, packet_second, packets = time.monotonic(), int(time.monotonic()), 0
        async with asyncio.timeout(settings.ASR_MAX_AUDIO_SECONDS + 15):
            while True:
                message = await websocket.receive()
                if message['type'] == 'websocket.disconnect':
                    raise WebSocketDisconnect()
                if message.get('bytes') is not None:
                    now = time.monotonic()
                    if int(now) != packet_second:
                        packet_second, packets = int(now), 0
                    packets += 1
                    if packets > 20:
                        raise ValueError('音频发送过于频繁')
                    audio.append(message['bytes'])
                    if now - last_check >= 5:
                        if not await authorized(body):
                            raise ValueError('登录或面试状态已变化')
                        last_check = now
                    changed.set()
                elif message.get('text') is not None:
                    if message['text'] != '{"type":"end"}':
                        raise ValueError('实时字幕指令无效')
                    ended.set()
                    changed.set()
                    return

    receiving, decoding = asyncio.create_task(receive()), asyncio.create_task(decode())
    try:
        await websocket.send_json({'type': 'ready', 'packet_ms': settings.ASR_LIVE_PACKET_MS})
        done, _ = await asyncio.wait((receiving, decoding), return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            await task
        if receiving in done and ended.is_set():
            # Let the current decode release its lease without killing prepared
            # weights, so the authoritative full-WAV transcription can reuse it.
            await decoding
            await websocket.send_json({'type': 'ended'})
    finally:
        ended.set()
        for task in (receiving, decoding):
            task.cancel()
        with anyio.CancelScope(shield=True):
            await asyncio.gather(receiving, decoding, return_exceptions=True)
        audio.pcm.clear()


async def serve(websocket: WebSocket, identifier, ticket):
    token, body, acquired, accepted = uuid.uuid4(), None, False, False
    try:
        if websocket.headers.get('origin') not in settings.cors_origin_list or not available():
            await websocket.close(code=1008)
            return
        body = verify_ticket(ticket, identifier)
        if not await authorized(body):
            await websocket.close(code=1008)
            return
        await consume_limits([(f"asr-live-minute:{body['owner']}", 60, 20)])
        acquired = await claim(body['owner'], token)
        if not acquired:
            await websocket.close(code=1008)
            return
        await websocket.accept()
        accepted = True
        await run_socket(websocket, body)
    except (ValueError, TimeoutError, HTTPException, WebSocketDisconnect, asr_resident.ResidentUnavailable):
        if accepted:
            try:
                await websocket.send_json({'type': 'error', 'message': '实时字幕暂不可用，录音结束后仍会完整转写。'})
            except (RuntimeError, WebSocketDisconnect):
                pass
    finally:
        if acquired:
            with anyio.CancelScope(shield=True):
                await release(body['owner'], token)
        try:
            await websocket.close(code=1000 if accepted else 1008)
        except (RuntimeError, WebSocketDisconnect):
            pass
