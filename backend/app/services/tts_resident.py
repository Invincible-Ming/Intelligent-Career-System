"""Start Qwen3-TTS on demand and reuse it over a Unix socket while warm."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import wave
from math import ceil
from pathlib import Path

import anyio

from app.core.config import settings

WORKER = Path(__file__).resolve().parents[3] / 'deploy/asr/synthesize.py'
_worker: asyncio.subprocess.Process | None = None


class ResidentUnavailable(RuntimeError):
    pass


def available() -> bool:
    return settings.TTS_RESIDENT_ENABLED and Path(settings.TTS_WORKER_SOCKET).is_socket()


async def _control(command: str) -> bool:
    if not available():
        return False
    writer = None
    try:
        async with asyncio.timeout(1):
            reader, writer = await asyncio.open_unix_connection(settings.TTS_WORKER_SOCKET)
            writer.write((json.dumps({'cmd': command}) + '\n').encode())
            await writer.drain()
            reply = json.loads(await reader.readline())
            return reply.get('ok') is True and reply.get('ready') is True and reply.get('sample_rate') == 24000
    except (OSError, ValueError, TimeoutError):
        return False
    finally:
        if writer is not None:
            writer.close()
            try:
                async with asyncio.timeout(1):
                    await writer.wait_closed()
            except (OSError, TimeoutError):
                pass


async def keep_warm() -> None:
    """Renew an existing warm worker without starting or loading one."""
    await _control('keepalive')


async def ensure_started() -> None:
    """Called only while holding the cross-process TTS inference lease."""
    global _worker
    if await _control('keepalive'):
        return
    socket_path = Path(settings.TTS_WORKER_SOCKET)
    try:
        if _worker is None or _worker.returncode is not None:
            socket_path.parent.mkdir(parents=True, exist_ok=True)
            _worker = await asyncio.create_subprocess_exec(
                settings.QWEN_TTS_PYTHON, str(WORKER), '--model', settings.QWEN_TTS_MODEL_PATH,
                '--serve', str(socket_path), '--idle', str(settings.TTS_RESIDENT_IDLE_SECONDS),
                '--timeout', str(ceil(settings.QWEN_TTS_TIMEOUT)), '--instruct', settings.QWEN_TTS_INSTRUCTION,
                '--lang-code', settings.QWEN_TTS_LANG_CODE,
                '--memory-mode', 'optimized' if settings.QWEN_TTS_LOW_MEMORY else 'standard',
                '--streaming-interval', str(settings.QWEN_TTS_STREAMING_INTERVAL),
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                env={'PATH': os.defpath, 'HF_HUB_OFFLINE': '1', 'TRANSFORMERS_OFFLINE': '1', 'PYTHONUNBUFFERED': '1'},
            )
        worker = _worker
        async with asyncio.timeout(settings.TTS_RESIDENT_TIMEOUT):
            while not await _control('status'):
                if worker.returncode is not None:
                    raise ResidentUnavailable('本地语音模型启动失败')
                await asyncio.sleep(.15)
    except (OSError, TimeoutError) as exc:
        raise ResidentUnavailable('本地语音模型启动失败或超时') from exc


async def close() -> None:
    global _worker
    worker, _worker = _worker, None
    if worker is None:
        return
    with anyio.CancelScope(shield=True):
        if worker.returncode is None:
            try:
                worker.terminate()
                async with asyncio.timeout(2):
                    await worker.wait()
                return
            except TimeoutError:
                try:
                    worker.kill()
                except ProcessLookupError:
                    pass
            except ProcessLookupError:
                pass
        await worker.wait()


def _wav(pcm: bytes, rate: int) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(pcm)
    return buffer.getvalue()


async def synthesize(text: str, voice: str, *, on_chunk=None) -> bytes:
    """Ask the resident worker for one synthesis; returns the complete WAV."""
    writer = None
    parts: list[bytes] = []
    rate = 0
    try:
        async with asyncio.timeout(settings.TTS_RESIDENT_TIMEOUT):
            reader, writer = await asyncio.open_unix_connection(
                settings.TTS_WORKER_SOCKET, limit=4 * 1024 * 1024)
            writer.write((json.dumps({
                "text": text,
                "voice": voice,
                "instruct": settings.QWEN_TTS_INSTRUCTION,
                "lang_code": settings.QWEN_TTS_LANG_CODE,
            }, ensure_ascii=False) + "\n").encode())
            await writer.drain()
            while True:
                line = await reader.readline()
                if not line:
                    raise ResidentUnavailable("本地语音服务提前断开")
                event = json.loads(line)
                kind = event.get("type")
                if kind == "audio":
                    pcm = base64.b64decode(event["pcm"], validate=True)
                    rate = int(event["sample_rate"])
                    parts.append(pcm)
                    if on_chunk is not None:
                        await on_chunk(_wav(pcm, rate))
                elif kind == "complete":
                    return _wav(b"".join(parts), rate or int(event["sample_rate"]))
                elif kind == "error":
                    raise ResidentUnavailable(f"本地语音合成失败（{event.get('message')}）")
    except (OSError, ValueError, KeyError, TimeoutError) as exc:
        raise ResidentUnavailable("本地语音服务不可用或超时") from exc
    finally:
        if writer is not None:
            try:
                writer.close()
                async with asyncio.timeout(1):
                    await writer.wait_closed()
            except (OSError, TimeoutError, RuntimeError):
                pass
