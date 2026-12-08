"""Bounded, offline Qwen3-TTS synthesis in a credential-free process.

All four project-local model paths share one PostgreSQL execution lease.
The scheduler unloads resident retrieval models before starting MLX synthesis.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
import tempfile
import wave
from math import ceil
from pathlib import Path

import anyio

from app.core.config import settings
from app.services import tts_resident
from app.services.local_inference import LocalInferenceBusy, local_inference

WORKER = tts_resident.WORKER
logger = logging.getLogger(__name__)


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


async def synthesize_local(text: str, voice: str, *, on_chunk=None) -> bytes:
    """Return a PCM WAV synthesized by the local MLX model."""
    if not availability()["available"]:
        raise QwenTtsError("本地语音模型未就绪，请检查 QWEN_TTS_MODEL_PATH 与 speech_tokenizer/")
    try:
        async with local_inference('tts', execution_seconds=settings.QWEN_TTS_TIMEOUT):
            if settings.TTS_RESIDENT_ENABLED:
                try:
                    await tts_resident.ensure_started()
                except tts_resident.ResidentUnavailable:
                    await tts_resident.close()
                    logger.warning('语音 Worker 启动失败，使用单次合成')
                else:
                    return await tts_resident.synthesize(text, voice, on_chunk=on_chunk)
            return await _synthesize(text, voice, on_chunk=on_chunk)
    except LocalInferenceBusy as exc:
        raise QwenTtsError(str(exc)) from None
    except TimeoutError:
        raise QwenTtsError("本地语音合成超时，请稍后重试") from None
    except tts_resident.ResidentUnavailable as exc:
        raise QwenTtsError(str(exc)) from None


async def synthesize_batch(tasks: list[dict], *, budget_seconds: float) -> dict[str, bytes]:
    """Synthesize several texts under one model load.

    ``tasks`` items are ``{"key", "text", "voice"}``; the return maps key → WAV.
    Used to warm every voice preview at once instead of paying a cold start per
    voice, which is the difference between 5 × 30s and 30s + 5 × 2s.
    """
    if not availability()["available"]:
        raise QwenTtsError("本地语音模型未就绪，请检查 QWEN_TTS_MODEL_PATH 与 speech_tokenizer/")
    if not tasks:
        return {}
    outputs: dict[str, bytes] = {}
    with tempfile.TemporaryDirectory(prefix="career-tts-batch-") as directory:
        root = Path(directory)
        manifest = []
        for index, task in enumerate(tasks):
            target = root / f"{index}.wav"
            manifest.append({"text": task["text"], "voice": task["voice"], "output": str(target)})
        (root / "tasks.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        env = {"PATH": os.defpath, "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
               "PYTHONUNBUFFERED": "1", "TMPDIR": directory, "TOKENIZERS_PARALLELISM": "false"}
        process = await asyncio.create_subprocess_exec(
            settings.QWEN_TTS_PYTHON, str(WORKER),
            "--model", settings.QWEN_TTS_MODEL_PATH,
            "--batch", str(root / "tasks.json"),
            "--instruct", settings.QWEN_TTS_INSTRUCTION,
            "--lang-code", settings.QWEN_TTS_LANG_CODE,
            "--timeout", str(ceil(budget_seconds)),
            "--memory-mode", "optimized" if settings.QWEN_TTS_LOW_MEMORY else "standard",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=env,
            limit=512 * 1024,
        )
        try:
            async with asyncio.timeout(budget_seconds):
                await process.communicate()
        except TimeoutError:
            process.kill()
            with anyio.CancelScope(shield=True):
                await process.wait()
            raise QwenTtsError("批量预热超时") from None
        for index, task in enumerate(tasks):
            target = root / f"{index}.wav"
            if not target.is_file():
                continue
            wav = target.read_bytes()
            try:
                _validate_wav(wav)
            except QwenTtsError:
                continue
            outputs[task["key"]] = wav
    return outputs


async def _synthesize(text: str, voice: str, *, on_chunk=None) -> bytes:
    process = None
    try:
        with tempfile.TemporaryDirectory(prefix="career-tts-") as directory:
            output = Path(directory) / "speech.wav"
            # No model keys, proxy settings or application secrets cross this boundary.
            env = {"PATH": os.defpath, "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
                   "PYTHONUNBUFFERED": "1", "TMPDIR": directory, "TOKENIZERS_PARALLELISM": "false"}
            stream_args = ['--stream-events'] if on_chunk is not None else []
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
                *stream_args,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=env,
                limit=512 * 1024,
            )
            try:
                async with asyncio.timeout(settings.QWEN_TTS_TIMEOUT):
                    if on_chunk is None:
                        await process.communicate()
                    else:
                        total = 0
                        async for line in process.stdout:
                            # Third-party loaders sometimes print progress on
                            # stdout. Only our typed audio records are accepted.
                            try:
                                event = json.loads(line)
                            except (ValueError, UnicodeDecodeError):
                                continue
                            if isinstance(event, dict) and event.get('type') == 'complete':
                                logger.info('本地 TTS 完成：load_s=%s generate_s=%s first_chunk_s=%s peak_metal_mib=%s',
                                            event.get('load_seconds'), event.get('generate_seconds'),
                                            event.get('first_chunk_seconds'), event.get('peak_metal_mib'))
                            if not isinstance(event, dict) or event.get('type') != 'audio':
                                continue
                            try:
                                pcm = base64.b64decode(event['pcm'], validate=True)
                                rate = event['sample_rate']
                            except (KeyError, ValueError, TypeError):
                                raise QwenTtsError('本地语音片段格式无效') from None
                            total += len(pcm)
                            if rate != 24000 or len(pcm) % 2 or total > 16 * 1024**2:
                                raise QwenTtsError('本地语音片段超出限制或格式无效')
                            if pcm:
                                buffer = io.BytesIO()
                                with wave.open(buffer, 'wb') as part:
                                    part.setnchannels(1)
                                    part.setsampwidth(2)
                                    part.setframerate(rate)
                                    part.writeframes(pcm)
                                await on_chunk(buffer.getvalue())
                        await process.wait()
            finally:
                if process.returncode is None:
                    process.kill()
                    with anyio.CancelScope(shield=True):
                        await process.wait()
            if process.returncode != 0 or not output.is_file():
                logger.warning("本地 TTS 进程未完成：exit_code=%s wav_exists=%s",
                               process.returncode, output.is_file())
                raise QwenTtsError("本地语音合成未完成，请重试")
            wav = output.read_bytes()
            _validate_wav(wav)
            return wav
    except TimeoutError:
        raise QwenTtsError("本地语音合成超时，请缩短朗读文本或切换云端朗读") from None
    except OSError:
        raise QwenTtsError("本地语音运行环境不可用") from None
