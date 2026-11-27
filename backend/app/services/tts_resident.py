"""Client for the resident Qwen3-TTS worker over a unix socket.

The worker keeps the MLX model warm between requests, so switching voices no
longer pays a 20-30s cold start. Callers fall back to the short-lived worker
when the socket is absent (feature disabled, or the process died).
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import wave
from pathlib import Path

from app.core.config import settings


class ResidentUnavailable(RuntimeError):
    pass


def available() -> bool:
    return settings.TTS_RESIDENT_ENABLED and Path(settings.TTS_WORKER_SOCKET).is_socket()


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
