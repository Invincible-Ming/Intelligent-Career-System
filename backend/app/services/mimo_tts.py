"""Xiaomi MiMo cloud TTS provider.

The API key never leaves the backend. The whole prompt goes out in one request:
MiMo owns sentence and paragraph prosody, so there is no client-side or
server-side segment assembly and no synthetic silence. Ticket signing, voice
whitelists and the audio cache live in app.services.tts so both providers can
share them.
"""
from __future__ import annotations

import asyncio
import base64
import binascii

import httpx

from app.core.config import settings


class MimoTtsError(RuntimeError):
    """Safe, user-facing TTS failure without upstream payloads."""


_ORIGINAL_ASYNC_CLIENT = httpx.AsyncClient
_shared_client: httpx.AsyncClient | None = None
_shared_loop: asyncio.AbstractEventLoop | None = None


def _get_client() -> tuple[httpx.AsyncClient, bool]:
    global _shared_client, _shared_loop
    if httpx.AsyncClient is not _ORIGINAL_ASYNC_CLIENT:
        return httpx.AsyncClient(trust_env=False, follow_redirects=False), True
    loop = asyncio.get_running_loop()
    if _shared_client is None or _shared_client.is_closed or _shared_loop is not loop:
        _shared_client = httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=4, keepalive_expiry=60),
        )
        _shared_loop = loop
    return _shared_client, False


async def close() -> None:
    global _shared_client, _shared_loop
    client, _shared_client, _shared_loop = _shared_client, None, None
    if client is not None and not client.is_closed:
        await client.aclose()


async def synthesize_mimo(text: str, voice: str) -> bytes:
    """One upstream call for the whole prompt; return the WAV bytes."""
    key = settings.MIMO_API_KEY.strip()
    if not key or not settings.MIMO_TTS_MODEL.strip():
        raise MimoTtsError("云端朗读未启用")
    # MiMo requires the text to be synthesized in an assistant message; the
    # user message carries only the style instruction.
    payload = {
        "model": settings.MIMO_TTS_MODEL,
        "messages": [
            {"role": "user", "content": settings.MIMO_TTS_INSTRUCTION},
            {"role": "assistant", "content": text},
        ],
        "audio": {"format": "wav", "voice": voice},
        "stream": False,
    }
    url = f"{settings.MIMO_BASE_URL.rstrip('/')}/chat/completions"
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    client, ephemeral = _get_client()
    try:
        response = await client.post(url, headers=headers, json=payload, timeout=settings.MIMO_TTS_TIMEOUT)
    except httpx.HTTPError as exc:
        raise MimoTtsError("语音合成服务不可用或超时") from exc
    finally:
        if ephemeral:
            await client.aclose()
    if response.status_code == 401:
        raise MimoTtsError("小米 MiMo 认证失败，请检查后端 MIMO_API_KEY")
    if response.status_code == 429:
        raise MimoTtsError("语音合成调用过于频繁，请稍后重试")
    if response.status_code == 403:
        raise MimoTtsError("当前账号无权调用语音合成模型")
    if not response.is_success:
        raise MimoTtsError(f"语音合成服务返回 {response.status_code}")
    try:
        encoded = response.json()["choices"][0]["message"]["audio"]["data"]
        return base64.b64decode(encoded, validate=True)
    except (KeyError, IndexError, TypeError, ValueError, binascii.Error) as exc:
        raise MimoTtsError("语音合成响应格式异常") from exc
