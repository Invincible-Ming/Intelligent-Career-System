"""Bounded WAV-only speech recognition in a credential-free local process.

ASR, TTS, embedding and reranking share one FIFO and inference lease. The local
broker can retain prepared weights; without it the original one-shot path works.
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import tempfile
import wave
from math import ceil
from pathlib import Path

import anyio
from fastapi import HTTPException

from app.core.config import settings
from app.services import asr_resident
from app.services.local_inference import LOCAL_MLX_LEASE as LOCAL_MLX_LEASE
from app.services.local_inference import LocalInferenceBusy, local_inference

WORKER = Path(__file__).resolve().parents[3] / "deploy/asr/transcribe.py"


def availability():
    ready = Path(settings.ASR_PYTHON).is_file() and (Path(settings.ASR_MODEL_PATH) / "model.safetensors").is_file()
    return {"available": ready, "max_seconds": settings.ASR_MAX_AUDIO_SECONDS,
            "max_upload_mb": settings.ASR_MAX_UPLOAD_MB}


def validate_wav(data):
    if not data or len(data) > settings.ASR_MAX_UPLOAD_MB * 1024**2:
        raise HTTPException(413, f"录音不得超过 {settings.ASR_MAX_UPLOAD_MB} MB")
    try:
        with wave.open(io.BytesIO(data)) as audio:
            frames, rate = audio.getnframes(), audio.getframerate()
            duration = frames / rate
            if (not 8000 <= rate <= 48000 or audio.getnchannels() not in (1, 2)
                    or audio.getsampwidth() not in (1, 2, 3, 4) or not 0 < duration <= settings.ASR_MAX_AUDIO_SECONDS):
                raise ValueError()
            expected = frames * audio.getnchannels() * audio.getsampwidth()
            if len(audio.readframes(frames)) != expected:
                raise ValueError()
        return duration
    except (wave.Error, EOFError, ValueError, ZeroDivisionError):
        raise HTTPException(422, f"请提供完整的 PCM WAV 录音，时长不超过 {settings.ASR_MAX_AUDIO_SECONDS} 秒") from None


async def transcribe(data):
    duration = validate_wav(data)
    if not availability()["available"]:
        raise HTTPException(503, "本地语音识别尚未配置，可以先用文字回答")
    try:
        async with local_inference('asr', execution_seconds=settings.ASR_TIMEOUT):
            if asr_resident.available():
                result = await asr_resident.transcribe(data)
                text = str(result.get('text', '')).strip()
                if not text or len(text) > 6000:
                    raise HTTPException(422, '没有识别到有效语音，请重录或使用文字回答')
                return {'text': text, 'audio_seconds': round(duration, 2), 'provider': 'local_mlx',
                        'model_reused': bool(result.get('reused'))}
            await asr_resident.unload()
            return await _transcribe(data, duration)
    except LocalInferenceBusy as exc:
        raise HTTPException(429, str(exc), headers={"Retry-After": "5"}) from None
    except TimeoutError:
        raise HTTPException(504, "本地语音识别超时，请缩短录音后重试") from None
    except asr_resident.ResidentUnavailable:
        raise HTTPException(503, '本地语音识别服务未完成处理，请稍后重试') from None


async def _transcribe(data, duration):
    process = None
    try:
        with tempfile.TemporaryDirectory(prefix="career-asr-") as directory:
            audio = Path(directory) / "answer.wav"
            audio.write_bytes(data)
            # No model keys, proxy settings or application secrets cross this boundary.
            env = {"PATH": os.defpath, "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
                   "PYTHONUNBUFFERED": "1", "TMPDIR": directory, "TOKENIZERS_PARALLELISM": "false"}
            process = await asyncio.create_subprocess_exec(
                settings.ASR_PYTHON, str(WORKER), "--model", settings.ASR_MODEL_PATH, "--audio", str(audio),
                "--timeout", str(ceil(settings.ASR_TIMEOUT)),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=env,
            )
            try:
                async with asyncio.timeout(settings.ASR_TIMEOUT):
                    stdout, _ = await process.communicate()
            finally:
                if process.returncode is None:
                    process.kill()
                    with anyio.CancelScope(shield=True):
                        await process.wait()
            if process.returncode != 0:
                raise HTTPException(503, "本地语音识别未完成，请重试或使用文字回答")
            try:
                text = json.loads(stdout.decode().strip().splitlines()[-1])["text"].strip()
                if not text or len(text) > 6000:
                    raise ValueError()
            except (ValueError, KeyError, IndexError, TypeError):
                raise HTTPException(422, "没有识别到有效语音，请重录或使用文字回答") from None
            return {"text": text, "audio_seconds": round(duration, 2), "provider": "local_mlx"}
    except TimeoutError:
        raise HTTPException(504, "本地语音识别超时，请缩短录音后重试") from None
    except OSError:
        raise HTTPException(503, "本地语音识别运行环境不可用，请使用文字回答") from None
