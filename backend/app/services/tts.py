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
import re
import time
import wave
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import anyio

from app.core.config import settings
from app.core.limits import speech_timeout
from app.services import mimo_tts, qwen_tts
from app.services.local_inference import LocalInferenceBusy, local_inference


class TtsError(RuntimeError):
    """Safe, user-facing synthesis failure for the API layer."""


# Qwen3-TTS CustomVoice ships nine speakers. The model also registers Ryan /
# Aiden (English), Ono_Anna (Japanese) and Sohee (Korean), but they read the
# Chinese interview script with a noticeable accent, so the picker stays on the
# five Mandarin voices; eric / dylan are dialect voices and labelled as such.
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
_CODE_FENCE_RE = re.compile(r"```[\s\S]*?(?:```|$)")
_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)]+\)")
_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_BARE_URL_RE = re.compile(r"https?://[^\s)\]>」』】]+")
_CITATION_RE = re.compile(r"(?:\[\s*\d+(?:\s*[,，\-–—]\s*\d+)*\s*\]|【\s*\d+\s*】)+")
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$", re.MULTILINE)
_HR_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$", re.MULTILINE)
_LINE_PREFIX_RE = re.compile(r"^[ \t]*(?:#{1,6}[ \t]+|>[ \t]*|[-*•][ \t]+)", re.MULTILINE)
_EMPHASIS_RE = re.compile(r"(\*{1,3}|_{1,3}|~~|`)(.+?)\1")

# Acronyms that TTS models tend to misread as whole words or slur into neighbors.
_SPOKEN_TECH_TERMS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bSHA[\s-]?(\d+)\b", re.IGNORECASE), r"S H A \1"),
    (re.compile(r"\bBGE\b"), "B G E"),
    (re.compile(r"\bJWT\b"), "J W T"),
    (re.compile(r"\bMCP\b"), "M C P"),
    (re.compile(r"\bLLM\b"), "L L M"),
    (re.compile(r"\bASR\b"), "A S R"),
    (re.compile(r"\bTTS\b"), "T T S"),
    (re.compile(r"\bOCR\b"), "O C R"),
    (re.compile(r"\bSSE\b"), "S S E"),
    (re.compile(r"\bSQL\b"), "S Q L"),
    (re.compile(r"\bORM\b"), "O R M"),
    (re.compile(r"\bCRUD\b"), "C R U D"),
    (re.compile(r"\bCI[/、]CD\b", re.IGNORECASE), "C I C D"),
    (re.compile(r"\bK8s\b", re.IGNORECASE), "Kubernetes"),
    (re.compile(r"\bnginx\b", re.IGNORECASE), "Engine X"),
    (re.compile(r"\bgRPC\b"), "g R P C"),
    (re.compile(r"\bagent\b"), "Agent"),
)


def sanitize_speech_text(text: str) -> str:
    """Normalize Markdown, citations, and symbols into speakable plain text."""
    value = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    value = _CODE_FENCE_RE.sub("\n代码片段请查看文字内容。\n", value)
    value = _IMAGE_RE.sub(lambda m: m.group(1).strip(), value)
    value = _LINK_RE.sub(r"\1", value)
    value = _BARE_URL_RE.sub("", value)
    value = _CITATION_RE.sub("", value)
    value = _TABLE_SEP_RE.sub("", value)
    value = _HR_RE.sub("", value)
    value = _LINE_PREFIX_RE.sub("", value)
    for _ in range(3):
        next_value = _EMPHASIS_RE.sub(r"\2", value)
        if next_value == value:
            break
        value = next_value
    value = value.replace("`", "").replace("**", "").replace("__", "").replace("~~", "")
    # Replace table pipes, parenthetical wrappers, and '+'/'/' joiners with natural spoken breaks.
    value = value.replace("|", "，")
    value = value.replace("（", "，").replace("）", "，").replace("(", "，").replace(")", "，")
    value = re.sub(r"(?<=[A-Za-z0-9])-(?=[A-Za-z0-9])", " ", value)
    value = re.sub(r"\s*\+\s*", " 加 ", value)
    value = re.sub(r"(?<=[A-Za-z0-9\u4e00-\u9fff])/(?=[A-Za-z\u4e00-\u9fff])", "、", value)
    # Give adjacent English tokens a real pause instead of a tight '、' that causes slurring.
    value = re.sub(r"(?<=[A-Za-z0-9])\s*、\s*(?=[A-Za-z0-9])", "， ", value)
    # Insert a thin space at Han/Latin boundaries first so \b word boundaries match
    # acronyms like "熟悉SQL" or "用BGE重排" and tokenize cleanly.
    value = re.sub(r"([\u4e00-\u9fff])([A-Za-z])", r"\1 \2", value)
    value = re.sub(r"([A-Za-z])([\u4e00-\u9fff])", r"\1 \2", value)
    for pattern, spoken in _SPOKEN_TECH_TERMS:
        value = pattern.sub(spoken, value)
    # Soften exclamation marks so local TTS does not suddenly jump into an excited/shouting tone.
    value = re.sub(r"[！!]+", "。", value)
    value = re.sub(r"[ \t]*([，。！？；：、])", r"\1", value)
    value = re.sub(r"，{2,}", "，", value)
    value = re.sub(r"，+([。！？；：])", r"\1", value)
    value = re.sub(r"([。！？；：])，+", r"\1", value)
    lines: list[str] = []
    for raw_line in value.splitlines():
        line = re.sub(r"^[ \t]*[，、]+", "", raw_line).strip()
        if line and not re.fullmatch(r"[，。！？；：、\-—·\s]+", line):
            lines.append(line)
    return "\n".join(lines)


def clean_text(text: str) -> str:
    """Sanitize markup, keep newlines as paragraph markers, and enforce length limits."""
    joined = sanitize_speech_text(text)
    if not joined:
        raise TtsError("没有可朗读的文本")
    limit = (settings.QWEN_TTS_MAX_CHARS if provider() == "qwen"
             else settings.MIMO_TTS_MAX_CHARS)
    if len(joined) > limit:
        raise TtsError("朗读文本过长")
    return joined


# Re-reading a question must not spend another synthesis call. The provider is
# part of the key so switching back and forth never replays the wrong voice.
_AUDIO_CACHE: dict[str, tuple[bytes, float]] = {}
_AUDIO_CACHE_MAX = 24
_AUDIO_CACHE_MAX_BYTES = 32 * 1024**2
_AUDIO_MAX_BYTES = 16 * 1024**2


@dataclass
class _Flight:
    task: asyncio.Task
    waiters: int = 0
    closing: bool = False
    chunks: list[bytes] = field(default_factory=list)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    bytes: int = 0


_INFLIGHT: dict[str, _Flight] = {}


def _instruction() -> str:
    return (settings.QWEN_TTS_INSTRUCTION if provider() == "qwen"
            else settings.MIMO_TTS_INSTRUCTION)


def _cache_key(text: str, voice: str, active: str) -> str:
    model = (settings.QWEN_TTS_MODEL_PATH if active == 'qwen' else settings.MIMO_TTS_MODEL)
    raw = "|".join(("v5", active, model, voice, _instruction(), settings.QWEN_TTS_LANG_CODE, text))
    return hashlib.sha256(raw.encode()).hexdigest()


def _disk_cache_path(key: str) -> Path:
    return Path(settings.TTS_CACHE_DIR) / f"{key}.wav"


def _cache_get(key: str) -> bytes | None:
    hit = _AUDIO_CACHE.get(key)
    if hit and hit[1] > time.time():
        return hit[0]
    _AUDIO_CACHE.pop(key, None)
    # Process restarts used to throw away every warm preview; the disk copy
    # makes a voice cost one cold start for the lifetime of the installation.
    path = _disk_cache_path(key)
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if not data or len(data) > _AUDIO_MAX_BYTES:
        return None
    _AUDIO_CACHE[key] = (data, time.time() + settings.TTS_TICKET_TTL)
    return data


def _cache_put(key: str, wav: bytes) -> None:
    if len(wav) > _AUDIO_MAX_BYTES:
        return
    for stale in [name for name, (_, expiry) in _AUDIO_CACHE.items() if expiry <= time.time()]:
        _AUDIO_CACHE.pop(stale, None)
    _AUDIO_CACHE.pop(key, None)
    while _AUDIO_CACHE and (len(_AUDIO_CACHE) >= _AUDIO_CACHE_MAX
                           or sum(len(item[0]) for item in _AUDIO_CACHE.values()) + len(wav) > _AUDIO_CACHE_MAX_BYTES):
        _AUDIO_CACHE.pop(next(iter(_AUDIO_CACHE)))
    _AUDIO_CACHE[key] = (wav, time.time() + settings.TTS_TICKET_TTL)
    try:
        path = _disk_cache_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(wav)
    except OSError:
        pass  # A missing cache directory must never fail a synthesis.


PREVIEW_TEXT = "你好，我是你的面试官。请简单介绍一下你最近做过的项目。"


async def warm_previews() -> dict:
    """Synthesize every selectable voice under a single model load.

    Switching voices is the slow path users notice: each new voice used to pay
    a 20-30s cold start. Warming them together means one load for all of them.
    """
    active = provider()
    if active != "qwen":
        return {"warmed": 0, "skipped": "provider"}
    voices = [row["id"] for row in available_voices()]
    if not voices:
        return {"warmed": 0, "skipped": "no-voices"}
    pending = [voice for voice in voices
               if _cache_get(_cache_key(PREVIEW_TEXT, voice, active)) is None]
    if not pending:
        return {"warmed": 0, "cached": len(voices)}
    if qwen_tts.tts_resident.available():
        warmed = 0
        for voice in pending:
            key = _cache_key(PREVIEW_TEXT, voice, active)
            try:
                wav = await qwen_tts.tts_resident.synthesize(PREVIEW_TEXT, voice)
                _cache_put(key, wav)
                warmed += 1
            except qwen_tts.tts_resident.ResidentUnavailable:
                break
        if warmed == len(pending):
            return {"warmed": warmed, "total": len(voices)}
        pending = [voice for voice in voices
                   if _cache_get(_cache_key(PREVIEW_TEXT, voice, active)) is None]
    budget = settings.QWEN_TTS_TIMEOUT * len(pending)
    tasks = [{"key": _cache_key(PREVIEW_TEXT, voice, active),
              "text": PREVIEW_TEXT, "voice": voice} for voice in pending]
    try:
        async with local_inference('tts', execution_seconds=budget):
            wavs = await qwen_tts.synthesize_batch(tasks, budget_seconds=budget)
    except LocalInferenceBusy:
        return {"warmed": 0, "skipped": "busy"}
    except (qwen_tts.QwenTtsError, TimeoutError):
        return {"warmed": 0, "skipped": "failed"}
    for key, wav in wavs.items():
        _cache_put(key, wav)
    return {"warmed": len(wavs), "total": len(voices)}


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
    async with _shared(content, selected, active, cache) as flight:
        return await asyncio.shield(flight.task)


@asynccontextmanager
async def _shared(content, selected, active, cache):
    flight = _INFLIGHT.get(cache)
    while flight is not None and flight.closing:
        # A previous last listener is still reaping its native child. Wait for
        # cleanup before retrying instead of joining an already-cancelled task.
        await asyncio.shield(asyncio.gather(flight.task, return_exceptions=True))
        if _INFLIGHT.get(cache) is flight:
            _INFLIGHT.pop(cache, None)
        flight = _INFLIGHT.get(cache)
    if flight is None:
        async def emit(wav):
            flight.bytes += len(wav)
            if flight.bytes > _AUDIO_MAX_BYTES:
                raise TtsError('朗读音频超过大小限制，请缩短文本')
            flight.chunks.append(wav)
            flight.changed.set()

        flight = _Flight(asyncio.create_task(_produce(content, selected, active, cache, on_chunk=emit)))
        flight.task.add_done_callback(lambda _: flight.changed.set())
        _INFLIGHT[cache] = flight
    flight.waiters += 1
    try:
        yield flight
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


def wav_chunks(wav):
    """Replay cached audio in small, independently decodable WAV frames."""
    with wave.open(io.BytesIO(wav), 'rb') as source:
        while pcm := source.readframes(source.getframerate()):
            buffer = io.BytesIO()
            with wave.open(buffer, 'wb') as target:
                target.setparams(source.getparams())
                target.writeframes(pcm)
            yield buffer.getvalue()


def _segments(text: str, limit: int) -> list[str]:
    """Prefer sentence boundaries while keeping every segment within the limit."""
    if len(text) <= limit:
        return [text]
    pieces: list[str] = []
    current = ""
    for piece in re.split(r"(?<=[。！？；!?;\n])", text):
        if not piece:
            continue
        if current and len(current) + len(piece) > limit:
            pieces.append(current)
            current = ""
        while len(piece) > limit:
            pieces.append(piece[:limit])
            piece = piece[limit:]
        current += piece
    if current:
        pieces.append(current)
    return [piece for piece in pieces if piece.strip()]


async def stream_long(text: str, voice: str | None = None):
    """Read aloud any length of answer by synthesizing sentence-sized pieces."""
    active = provider()
    if active == "local":
        raise TtsError("服务端朗读未启用")
    limit = (settings.QWEN_TTS_MAX_CHARS if active == "qwen"
             else settings.MIMO_TTS_MAX_CHARS)
    cleaned = sanitize_speech_text(text)
    if not cleaned:
        raise TtsError("没有可朗读的文本")
    for segment in _segments(cleaned, limit):
        async with aclosing(stream(segment, voice)) as chunks:
            async for chunk in chunks:
                yield chunk


async def stream(text: str, voice: str | None = None):
    """Yield live chunks, sharing synthesis/cache with ordinary WAV callers.

    The final task must succeed before the endpoint emits a completion event.
    Cancelling the last subscriber reaps the worker before releasing its slot.
    """
    active = provider()
    if active == 'local':
        raise TtsError('服务端朗读未启用')
    selected, content = normalize_voice(voice), clean_text(text)
    cache = _cache_key(content, selected, active)
    cached = _cache_get(cache)
    if cached is not None:
        for chunk in wav_chunks(cached):
            yield chunk
        return
    async with _shared(content, selected, active, cache) as flight:
        index = 0
        while True:
            while index < len(flight.chunks):
                chunk = flight.chunks[index]
                index += 1
                yield chunk
            if flight.task.done():
                wav = await asyncio.shield(flight.task)
                if not index:
                    for chunk in wav_chunks(wav):
                        yield chunk
                return
            flight.changed.clear()
            await flight.changed.wait()


async def _produce(content: str, selected: str, active: str, cache: str, *, on_chunk=None) -> bytes:
    try:
        timeout = (settings.QWEN_TTS_TIMEOUT + settings.LOCAL_INFERENCE_QUEUE_TIMEOUT
                   + settings.LOCAL_INFERENCE_HANDOFF_TIMEOUT if active == "qwen" else settings.MIMO_TTS_TIMEOUT)
        # A stream of new listeners must not extend the shared task's lifetime.
        async with asyncio.timeout(timeout):
            if active == "qwen":
                wav = await qwen_tts.synthesize_local(content, selected, on_chunk=on_chunk)
            else:
                wav = await mimo_tts.synthesize_mimo(content, selected)
    except TimeoutError:
        raise TtsError("语音合成超时，请缩短朗读文本或稍后重试") from None
    except (mimo_tts.MimoTtsError, qwen_tts.QwenTtsError) as exc:
        raise TtsError(str(exc)) from None
    try:
        if len(wav) > _AUDIO_MAX_BYTES:
            raise TtsError('朗读音频超过大小限制，请缩短文本')
        with wave.open(io.BytesIO(wav)) as check:
            if not check.getnframes():
                raise TtsError("语音文件为空")
    except (wave.Error, EOFError, OSError) as exc:
        raise TtsError("语音文件无效") from exc
    _cache_put(cache, wav)
    return wav
