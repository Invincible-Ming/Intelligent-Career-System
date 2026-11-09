"""Bounded, offline Qwen3-TTS synthesis in a short-lived credential-free process.

All four project-local model paths share one PostgreSQL execution lease.
The scheduler unloads resident retrieval models before starting MLX synthesis.
"""
from __future__ import annotations

import asyncio
import io
import os
import tempfile
import wave
from math import ceil
from pathlib import Path

import anyio

from app.core.config import settings
from app.services.local_inference import LocalInferenceBusy, local_inference

WORKER = Path(__file__).resolve().parents[3] / "deploy/asr/synthesize.py"


class QwenTtsError(RuntimeError):
    """Safe, user-facing local TTS failure."""


def availability():
    root = Path(settings.QWEN_TTS_MODEL_PATH)
    ready = (Path(settings.QWEN_TTS_PYTHON).is_file()
             and (root / "model.safetensors").is_file()
             and (root / "speech_tokenizer" / "model.safetensors").is_file())
    return {"available": ready, "model": root.name}


def _validate_wav(data: bytes) -> None:
    try:
        with wave.open(io.BytesIO(data)) as audio:
            if not audio.getnframes() or audio.getnchannels() not in (1, 2):
                raise ValueError()
    except (wave.Error, EOFError, ValueError, OSError) as exc:
        raise QwenTtsError("本地语音文件无效") from exc


async def synthesize_local(text: str, voice: str) -> bytes:
    """Return a PCM WAV synthesized by the local MLX model."""
    if not availability()["available"]:
        raise QwenTtsError("本地语音模型未就绪，请检查 QWEN_TTS_MODEL_PATH 与 speech_tokenizer/")
    try:
        async with local_inference('tts', execution_seconds=settings.QWEN_TTS_TIMEOUT):
            return await _synthesize(text, voice)
    except LocalInferenceBusy as exc:
        raise QwenTtsError(str(exc)) from None
    except TimeoutError:
        raise QwenTtsError("本地语音合成超时，请稍后重试") from None


async def _synthesize(text: str, voice: str) -> bytes:
    process = None
    try:
        with tempfile.TemporaryDirectory(prefix="career-tts-") as directory:
            output = Path(directory) / "speech.wav"
            # No model keys, proxy settings or application secrets cross this boundary.
            env = {"PATH": os.defpath, "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
                   "PYTHONUNBUFFERED": "1", "TMPDIR": directory, "TOKENIZERS_PARALLELISM": "false"}
            process = await asyncio.create_subprocess_exec(
                settings.QWEN_TTS_PYTHON, str(WORKER),
                "--model", settings.QWEN_TTS_MODEL_PATH,
                "--text", text, "--voice", voice,
                "--instruct", settings.QWEN_TTS_INSTRUCTION,
                "--lang-code", settings.QWEN_TTS_LANG_CODE,
                "--output", str(output),
                "--timeout", str(ceil(settings.QWEN_TTS_TIMEOUT)),
                "--memory-mode", "optimized" if settings.QWEN_TTS_LOW_MEMORY else "standard",
                "--streaming-interval", str(settings.QWEN_TTS_STREAMING_INTERVAL),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=env,
            )
            try:
                async with asyncio.timeout(settings.QWEN_TTS_TIMEOUT):
                    await process.communicate()
            finally:
                if process.returncode is None:
                    process.kill()
                    with anyio.CancelScope(shield=True):
                        await process.wait()
            if process.returncode != 0 or not output.is_file():
                raise QwenTtsError("本地语音合成未完成，请重试")
            wav = output.read_bytes()
            _validate_wav(wav)
            return wav
    except TimeoutError:
        raise QwenTtsError("本地语音合成超时，请缩短朗读文本或切换云端朗读") from None
    except OSError:
        raise QwenTtsError("本地语音运行环境不可用") from None
