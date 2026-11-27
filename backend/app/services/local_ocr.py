"""Local OCR through a short-lived mlx-vlm subprocess.

Mirrors local_asr.py: no resident daemon, no HTTP port. Each call spawns the
worker in a throwaway temp dir with a whitelisted environment, so model keys
and proxy settings never cross the boundary.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import tempfile
from pathlib import Path

import anyio

from app.core.config import settings

WORKER = Path(__file__).resolve().parents[3] / "deploy/ocr/recognize.py"

# Kept process-local so a worker crash cannot corrupt any shared state.
class LocalOcrError(RuntimeError):
    pass


async def recognize(base64_image: str) -> str:
    model_path = settings.OCR_MODEL_PATH.strip()
    if not model_path:
        raise LocalOcrError("本地 OCR 模型未配置：请在 .env 设置 OCR_MODEL_PATH")
    if not Path(model_path).is_dir():
        raise LocalOcrError(f"本地 OCR 模型目录不存在：{model_path}")
    if not base64_image:
        raise LocalOcrError("图片数据为空")

    process = None
    try:
        with tempfile.TemporaryDirectory(prefix="career-ocr-") as directory:
            image = Path(directory) / "page.png"
            image.write_bytes(base64.b64decode(base64_image))
            # No model keys, proxy settings or application secrets cross this boundary.
            env = {
                "PATH": os.defpath,
                "HF_HUB_OFFLINE": "1",
                "TRANSFORMERS_OFFLINE": "1",
                "PYTHONUNBUFFERED": "1",
                "TMPDIR": directory,
                "TOKENIZERS_PARALLELISM": "false",
            }
            process = await asyncio.create_subprocess_exec(
                settings.OCR_PYTHON,
                str(WORKER),
                "--model",
                model_path,
                "--image",
                str(image),
                "--prompt",
                settings.OCR_PROMPT_OVERRIDE.strip() or "OCR",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=env,
            )
            try:
                async with asyncio.timeout(settings.OCR_TIMEOUT):
                    stdout, _ = await process.communicate()
            finally:
                if process.returncode is None:
                    process.kill()
                    with anyio.CancelScope(shield=True):
                        await process.wait()

            if process.returncode != 0:
                raise LocalOcrError("本地 OCR 未完成，请检查模型是否可用")

            try:
                # Third-party loaders may print progress on stdout; only the
                # last line is our typed record.
                text = json.loads(stdout.decode().strip().splitlines()[-1])["text"]
            except (ValueError, KeyError, IndexError, TypeError):
                raise LocalOcrError("本地 OCR 输出无法解析") from None

            text = text.strip()
            # Dedicated OCR models such as xiaomi-ocr wrap the body in <doc>.
            text = re.sub(r"^\s*<doc>\s*", "", text)
            text = re.sub(r"\s*</doc>\s*$", "", text).strip()
            if not text:
                raise LocalOcrError("本地 OCR 没有识别到文字，请检查图片清晰度")
            if len(text) > settings.MAX_PARSED_DOCUMENT_CHARS:
                raise LocalOcrError("OCR 结果超出文本限制")
            return text
    except TimeoutError:
        raise LocalOcrError("本地 OCR 超时，请缩短文档或调大 OCR_TIMEOUT") from None
    except OSError as exc:
        raise LocalOcrError(f"本地 OCR 运行环境不可用：{exc}") from None
