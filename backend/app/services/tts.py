"""Voice interviewer TTS: one ticket/cache layer over a local or cloud provider.

The Streamlit recorder lives in an iframe that must never receive the user's
access token. A short-lived HMAC capability URL grants synthesis of exactly one
text with exactly one whitelisted voice. Switching TTS_PROVIDER changes the
voice catalogue but not this contract: the frontend keeps rendering whatever
/options returns, so the picker survives both providers.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import io
import json
import time
import wave
from dataclasses import dataclass

import anyio

from app.core.config import settings
from app.core.limits import speech_timeout
from app.services import mimo_tts, qwen_tts


class TtsError(RuntimeError):
    """Safe, user-facing synthesis failure for the API layer."""


# Qwen3-TTS CustomVoice ships nine speakers. Only the Chinese ones belong in
# an interview picker; eric / dylan are dialect voices and are labelled as such.
QWEN_VOICE_LABELS: dict[str, str] = {
    "uncle_fu": "中文 · 沉稳男声",
    "vivian": "中文 · 明亮女声",
    "serena": "中文 · 温柔女声",
    "dylan": "中文 · 北京话男声",
    "eric": "中文 · 四川话男声",
}
QWEN_VOICE_NAMES: dict[str, str] = {
    "uncle_fu": "沉稳男声 · 傅叔",
    "vivian": "明亮女声 · Vivian",
    "serena": "温柔女声 · Serena",
    "dylan": "北京话男声",
    "eric": "四川话男声",
}
# Official mimo-v2.5-tts Chinese presets; extra voices remain configurable
# through MIMO_TTS_VOICE but are not offered in the picker.
MIMO_VOICE_LABELS: dict[str, str] = {
    "冰糖": "中文 · 女声",
    "茉莉": "中文 · 女声",
    "苏打": "中文 · 男声",
    "白桦": "中文 · 男声",
}


def provider() -> str:
    """Resolve the configured provider, degrading to browser speechSynthesis."""
    configured = settings.TTS_PROVIDER.strip().lower()
    if configured == "qwen" and qwen_tts.availability()["available"]:
        return "qwen"
    if configured == "mimo" and settings.MIMO_API_KEY.strip() and settings.MIMO_TTS_MODEL.strip():
        return "mimo"
    return "local"


def enabled() -> bool:
    return provider() != "local"


def _voice_table() -> dict[str, str]:
    active = provider()
    if active == "qwen":
        return QWEN_VOICE_LABELS
    if active == "mimo":
        return MIMO_VOICE_LABELS
    return {}


def default_voice() -> str:
    table = _voice_table()
    if not table:
        return ""
    active = provider()
    candidate = (settings.QWEN_TTS_VOICE if active == "qwen" else settings.MIMO_TTS_VOICE).strip()
    return candidate if candidate in table else next(iter(table))


def normalize_voice(value: str | None) -> str:
    """Whitelist check; never let a client-supplied voice reach a provider verbatim."""
    table = _voice_table()
    candidate = (value or "").strip()
    return candidate if candidate in table else default_voice()


def available_voices() -> list[dict[str, str]]:
    table = _voice_table()
    if not table:
        return []
    names = QWEN_VOICE_NAMES if provider() == "qwen" else {}
    return [{"id": name, "label": table[name], "name": names.get(name, name)} for name in table]


def describe() -> dict:
    active = provider()
    return {"provider": active, "voices": available_voices(),
            "default_voice": default_voice(),
            "timeout_seconds": speech_timeout(),
            "max_chars": (settings.QWEN_TTS_MAX_CHARS if active == "qwen"
                          else settings.MIMO_TTS_MAX_CHARS)}


# --------------------------------------------------------------------------
# Short-lived capability tickets
# --------------------------------------------------------------------------
def _ticket_key() -> bytes:
    # Prefer a dedicated secret; fall back to secrets the backend already owns
    # so a fully offline deployment needs no extra configuration.
    secret = (settings.TTS_TICKET_SECRET or settings.MIMO_API_KEY
              or settings.DATABASE_URL).strip()
    return hashlib.sha256(b"career-speech-ticket\0" + secret.encode()).digest()


def text_digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:24]


def issue_ticket(*, user_id, session_id, text: str, voice: str) -> str:
    # The provider and voice are signed in, so /speech never trusts a voice
    # from the request body and a cached WAV cannot be served under another
    # provider's voice catalogue.
    payload = {
        "u": str(user_id), "s": str(session_id), "h": text_digest(text),
        "p": provider(), "v": normalize_voice(voice),
        "e": int(time.time()) + settings.TTS_TICKET_TTL,
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    body = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    signature = hmac.new(_ticket_key(), body.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{body}.{signature}"


def verify_ticket(ticket: str, *, session_id, text: str) -> tuple[str, str]:
    """Return (owner id, voice), or raise TtsError for an invalid ticket."""
    try:
        body, signature = ticket.split(".", 1)
        expected = hmac.new(_ticket_key(), body.encode(), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(signature, expected):
            raise ValueError("bad signature")
        payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        if payload["s"] != str(session_id) or payload["e"] < int(time.time()):
            raise ValueError("expired or wrong session")
        if not hmac.compare_digest(payload["h"], text_digest(text)):
            raise ValueError("text mismatch")
        # A ticket minted under the other provider must not replay its voice.
        if payload.get("p") != provider():
            raise ValueError("stale provider")
        # Tickets minted before the picker existed have no "v" field.
        return str(payload["u"]), normalize_voice(payload.get("v"))
    except (ValueError, KeyError, TypeError, AttributeError, binascii.Error) as exc:
        raise TtsError("语音凭证无效或已过期，请刷新页面重试") from exc


# --------------------------------------------------------------------------
# Text preparation and provider dispatch
# --------------------------------------------------------------------------
def clean_text(text: str) -> str:
    """Keep newlines as paragraph markers; reject oversized prompts early."""
    parts = [part.strip() for part in (text or "").splitlines() if part.strip()]
    if not parts:
        raise TtsError("没有可朗读的文本")
    joined = "\n".join(parts)
    limit = (settings.QWEN_TTS_MAX_CHARS if provider() == "qwen"
             else settings.MIMO_TTS_MAX_CHARS)
    if len(joined) > limit:
        raise TtsError("朗读文本过长")
    return joined


# Re-reading a question must not spend another synthesis call. The provider is
# part of the key so switching back and forth never replays the wrong voice.
_AUDIO_CACHE: dict[str, tuple[bytes, float]] = {}
_AUDIO_CACHE_MAX = 24


@dataclass
class _Flight:
    task: asyncio.Task
    waiters: int = 0
    closing: bool = False


_INFLIGHT: dict[str, _Flight] = {}


def _instruction() -> str:
    return (settings.QWEN_TTS_INSTRUCTION if provider() == "qwen"
            else settings.MIMO_TTS_INSTRUCTION)


def _cache_key(text: str, voice: str, active: str) -> str:
    raw = "|".join((active, voice, _instruction(), text))
    return hashlib.sha256(raw.encode()).hexdigest()


def _cache_get(key: str) -> bytes | None:
    hit = _AUDIO_CACHE.get(key)
    if hit and hit[1] > time.time():
        return hit[0]
    _AUDIO_CACHE.pop(key, None)
    return None


def _cache_put(key: str, wav: bytes) -> None:
    if len(_AUDIO_CACHE) >= _AUDIO_CACHE_MAX:
        for stale in [name for name, (_, expiry) in _AUDIO_CACHE.items() if expiry <= time.time()]:
            _AUDIO_CACHE.pop(stale, None)
        while len(_AUDIO_CACHE) >= _AUDIO_CACHE_MAX:
            _AUDIO_CACHE.pop(next(iter(_AUDIO_CACHE)))
    _AUDIO_CACHE[key] = (wav, time.time() + settings.TTS_TICKET_TTL)


async def synthesize(text: str, voice: str | None = None) -> bytes:
    """Share work in one API process; cancel it only after the last listener leaves."""
    active = provider()
    if active == "local":
        raise TtsError("服务端朗读未启用，将使用本机语音")
    selected = normalize_voice(voice)
    content = clean_text(text)
    cache = _cache_key(content, selected, active)
    cached = _cache_get(cache)
    if cached is not None:
        return cached
    flight = _INFLIGHT.get(cache)
    if flight is not None and flight.closing:
        # A previous last listener is still reaping its native child. Wait for
        # cleanup before retrying instead of joining an already-cancelled task.
        await asyncio.shield(asyncio.gather(flight.task, return_exceptions=True))
        if _INFLIGHT.get(cache) is flight:
            _INFLIGHT.pop(cache, None)
        return await synthesize(text, voice)
    if flight is None:
        flight = _Flight(asyncio.create_task(_produce(content, selected, active, cache)))
        _INFLIGHT[cache] = flight
    flight.waiters += 1
    try:
        return await asyncio.shield(flight.task)
    finally:
        flight.waiters -= 1
        if not flight.waiters:
            # Keep the entry until cleanup completes: a new listener arriving
            # during cleanup should not start overlapping native inference.
            flight.closing = True
            if not flight.task.done():
                flight.task.cancel()
            with anyio.CancelScope(shield=True):
                await asyncio.gather(flight.task, return_exceptions=True)
            if _INFLIGHT.get(cache) is flight:
                _INFLIGHT.pop(cache, None)


async def _produce(content: str, selected: str, active: str, cache: str) -> bytes:
    try:
        timeout = (settings.QWEN_TTS_TIMEOUT + settings.LOCAL_INFERENCE_QUEUE_TIMEOUT
                   + settings.LOCAL_INFERENCE_HANDOFF_TIMEOUT if active == "qwen" else settings.MIMO_TTS_TIMEOUT)
        # A stream of new listeners must not extend the shared task's lifetime.
        async with asyncio.timeout(timeout):
            if active == "qwen":
                wav = await qwen_tts.synthesize_local(content, selected)
            else:
                wav = await mimo_tts.synthesize_mimo(content, selected)
    except TimeoutError:
        raise TtsError("语音合成超时，请缩短朗读文本或稍后重试") from None
    except (mimo_tts.MimoTtsError, qwen_tts.QwenTtsError) as exc:
        raise TtsError(str(exc)) from None
    try:
        with wave.open(io.BytesIO(wav)) as check:
            if not check.getnframes():
                raise TtsError("语音文件为空")
    except (wave.Error, EOFError, OSError) as exc:
        raise TtsError("语音文件无效") from exc
    _cache_put(cache, wav)
    return wav
