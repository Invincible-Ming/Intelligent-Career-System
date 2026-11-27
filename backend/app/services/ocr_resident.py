"""Client for one host-local OCR model served over a unix socket.

Hot path: the broker keeps the mlx-vlm child warm, so a page costs inference
only. Callers fall back to local_ocr.recognize() when this is unavailable.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from app.core.config import settings

READ_LIMIT = 16 * 1024 * 1024


class ResidentUnavailable(RuntimeError):
    pass


def available():
    return settings.OCR_RESIDENT_ENABLED and Path(settings.OCR_WORKER_SOCKET).is_socket()


async def request(command, *, deadline_seconds):
    writer = None
    try:
        async with asyncio.timeout(deadline_seconds):
            reader, writer = await asyncio.open_unix_connection(
                settings.OCR_WORKER_SOCKET, limit=READ_LIMIT)
            writer.write((json.dumps(command) + "\n").encode())
            await writer.drain()
            line = await reader.readline()
            result = json.loads(line)
            if not result.get("ok"):
                raise ResidentUnavailable("本地 OCR 服务未完成处理")
            return result
    except (OSError, ValueError, TimeoutError) as exc:
        raise ResidentUnavailable("本地 OCR 服务不可用或超时") from exc
    finally:
        if writer is not None:
            writer.close()
            try:
                async with asyncio.timeout(1):
                    await writer.wait_closed()
            except (OSError, TimeoutError):
                pass


async def recognize(base64_image: str, *, prompt: str = "") -> str:
    command = {"cmd": "recognize", "image": base64_image}
    if prompt:
        command["prompt"] = prompt
    result = await request(command, deadline_seconds=settings.OCR_TIMEOUT)
    text = (result.get("text") or "").strip()
    if not text:
        raise ResidentUnavailable("本地 OCR 没有识别到文字")
    return text


async def warm(keep_alive: int = 0):
    if not available():
        return None
    command = {"cmd": "warm"}
    if keep_alive:
        command["keep_alive"] = keep_alive
    return await request(command, deadline_seconds=settings.OCR_RESIDENT_LOAD_TIMEOUT)


async def unload():
    # Even if the feature has just been disabled, release an old resident child.
    if not Path(settings.OCR_WORKER_SOCKET).is_socket():
        return
    result = await request({"cmd": "unload"}, deadline_seconds=settings.OCR_RESIDENT_LOAD_TIMEOUT)
    if result.get("loaded") or result.get("model_pid"):
        raise ResidentUnavailable("本地 OCR 尚未确认释放")
