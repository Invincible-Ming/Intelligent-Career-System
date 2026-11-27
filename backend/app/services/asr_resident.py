"""Client for one host-local ASR model, with best-effort background preparation."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import wave
from pathlib import Path

from app.core.config import settings

logger = logging.getLogger(__name__)
_warming: asyncio.Task | None = None


class ResidentUnavailable(RuntimeError):
    pass


def available():
    return settings.ASR_RESIDENT_ENABLED and Path(settings.ASR_WORKER_SOCKET).is_socket()


async def request(command, *, deadline_seconds):
    writer = None
    try:
        async with asyncio.timeout(deadline_seconds):
            reader, writer = await asyncio.open_unix_connection(settings.ASR_WORKER_SOCKET, limit=128 * 1024)
            writer.write((json.dumps(command) + '\n').encode())
            await writer.drain()
            line = await reader.readline()
            result = json.loads(line)
            if not result.get('ok'):
                raise ResidentUnavailable('本地 ASR 服务未完成处理')
            return result
    except (OSError, ValueError, TimeoutError) as exc:
        raise ResidentUnavailable('本地 ASR 服务不可用或超时') from exc
    finally:
        if writer is not None:
            try:
                writer.close()
                async with asyncio.timeout(1):
                    await writer.wait_closed()
            except (OSError, TimeoutError, RuntimeError):
                pass


async def unload():
    # Even if the feature has just been disabled, release an old resident child.
    if not Path(settings.ASR_WORKER_SOCKET).is_socket():
        return
    result = await request({'cmd': 'unload'}, deadline_seconds=settings.LOCAL_INFERENCE_HANDOFF_TIMEOUT)
    if result.get('loaded') or result.get('model_pid'):
        raise ResidentUnavailable('本地 ASR 尚未确认释放')


async def transcribe(data):
    return await request({'cmd': 'transcribe', 'audio': base64.b64encode(data).decode('ascii')},
                         deadline_seconds=settings.ASR_TIMEOUT)


def prepare_after_tts(audio_seconds=0):
    """Only call after successful synthesis/child reaping. No user audio needed.

    A single task per API process, plus the shared inference lease and the host
    broker, prevents duplicate weights across listeners and backend workers.
    """
    global _warming
    if not settings.ASR_PRELOAD_AFTER_TTS or not available():
        return
    if _warming is not None and not _warming.done():
        return
    # Cover this question's playback + maximum answer length, up to 15 minutes.
    keep_alive = min(900, max(settings.ASR_RESIDENT_IDLE_SECONDS,
                              audio_seconds + settings.ASR_MAX_AUDIO_SECONDS + 30))
    _warming = asyncio.create_task(_prepare(keep_alive))


def prepare_after_wav(wav):
    try:
        with wave.open(io.BytesIO(wav), 'rb') as audio:
            seconds = audio.getnframes() / audio.getframerate()
    except (wave.Error, EOFError, OSError, ZeroDivisionError):
        return
    prepare_after_tts(seconds)


async def _prepare(keep_alive):
    from app.services.local_inference import local_inference

    try:
        async with local_inference('asr', execution_seconds=settings.ASR_RESIDENT_LOAD_TIMEOUT):
            result = await request({'cmd': 'warm', 'keep_alive': keep_alive},
                                   deadline_seconds=settings.ASR_RESIDENT_LOAD_TIMEOUT)
        logger.info('ASR 后台准备完成：reused=%s load_s=%s', result.get('reused'), result.get('load_seconds'))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # Preparation is optional; never turn a successful TTS into an error.
        logger.warning('ASR 后台准备未完成，转写时按需重试（%s）', type(exc).__name__)


async def close():
    global _warming
    if _warming is not None:
        _warming.cancel()
        await asyncio.gather(_warming, return_exceptions=True)
        _warming = None
