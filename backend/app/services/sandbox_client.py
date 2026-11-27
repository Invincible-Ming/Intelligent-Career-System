"""Untrusted file parsing through the local, Docker-owning Runner socket."""
from __future__ import annotations

import asyncio
import base64
import json
import uuid
from pathlib import Path

import httpx

from app.core.config import settings
from app.core.limits import check_operation_deadline
from app.services.document_pipeline import PIPELINE_VERSION, Block


async def check_runner() -> bool:
    if not settings.SANDBOX_DOCUMENTS_ENABLED:
        return True
    try:
        transport = httpx.AsyncHTTPTransport(uds=settings.SANDBOX_RUNNER_SOCKET)
        async with httpx.AsyncClient(transport=transport, base_url="http://sandbox", timeout=4) as client:
            response = await client.get("/health")
            return response.status_code == 200
    except (httpx.HTTPError, OSError):
        return False


class SandboxUnavailable(RuntimeError):
    """沙箱 Runner 不可用——用户可以自己解决的前置条件问题。

    单独定义类型，让上传端点能把它转成 503 + 明确的操作指引，
    而不是含糊的 500。
    """


class SandboxBusy(SandboxUnavailable):
    """Retryable resource admission refusal, not a broken document."""


async def parse_document(*, owner_id: uuid.UUID, run_id: uuid.UUID, data: bytes,
                         extension: str, ocr, max_chars: int) -> list[Block]:
    if not settings.SANDBOX_DOCUMENTS_ENABLED:
        raise RuntimeError("文档沙箱未启用")
    if not Path(settings.SANDBOX_RUNNER_SOCKET).exists():
        raise SandboxUnavailable(
            "文档解析沙箱未启动。请在项目根目录执行：python deploy/sandbox/start.py"
        )
    transport = httpx.AsyncHTTPTransport(uds=settings.SANDBOX_RUNNER_SOCKET)
    session_id = None
    completed = False
    timeout = httpx.Timeout(connect=4.0, read=settings.UPLOAD_TOTAL_TIMEOUT, write=30.0, pool=4.0)
    async with httpx.AsyncClient(transport=transport, base_url="http://sandbox", timeout=timeout) as client:
        try:
            async with client.stream("POST", "/parse", json={
                "owner_id": str(owner_id), "run_id": str(run_id), "extension": extension,
                "data": base64.b64encode(data).decode("ascii"), "max_chars": max_chars,
            }) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    check_operation_deadline()
                    if not line:
                        continue
                    message = json.loads(line)
                    if message.get("type") == "start":
                        session_id = message["session_id"]
                    elif message.get("type") == "busy":
                        raise SandboxBusy("解析资源繁忙，文档将继续排队")
                    elif message.get("type") == "ocr":
                        if not session_id:
                            raise RuntimeError("OCR 会话无效")
                        text = await ocr(message["image"])
                        if len(text) > max_chars:
                            raise ValueError("OCR 结果超出文本限制")
                        reply = await client.post(f"/ocr/{session_id}", json={"text": text})
                        reply.raise_for_status()
                    elif message.get("type") == "result":
                        if message.get("pipeline_version") != PIPELINE_VERSION:
                            raise SandboxUnavailable("解析沙箱版本不一致，请重新构建解析镜像并重启后端")
                        rows = message.get("blocks")
                        if not isinstance(rows, list) or len(rows) > 10000:
                            raise ValueError("文档结构超出限制")
                        blocks = [Block(**row) for row in rows]
                        if sum(len(block.text) for block in blocks) > max_chars:
                            raise ValueError("文档文本超出限制")
                        completed = True
                        return blocks
                    else:
                        raise RuntimeError(
                            "文档沙箱处理失败：" + json.dumps(message, ensure_ascii=False)[:300]
                        )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 413:
                raise ValueError("文档超过沙箱解析大小上限，请拆分或压缩文件") from exc
            if exc.response.status_code == 422:
                raise SandboxUnavailable("沙箱拒绝了解析参数，请检查后端与 Runner 的版本及大小限制配置") from exc
            raise SandboxUnavailable(f"文档沙箱请求失败（HTTP {exc.response.status_code}），请检查 Runner 状态") from exc
        except (httpx.HTTPError, OSError) as exc:
            raise SandboxUnavailable("文档沙箱连接异常，请检查 Docker 与 Sandbox Runner 状态") from exc
        finally:
            if session_id and not completed:
                async def stop_remote():
                    try:
                        fresh = httpx.AsyncHTTPTransport(uds=settings.SANDBOX_RUNNER_SOCKET)
                        async with httpx.AsyncClient(transport=fresh, base_url="http://sandbox",
                                                     timeout=3) as cancel_client:
                            await cancel_client.post(f"/cancel/{session_id}")
                    except (httpx.HTTPError, OSError):
                        pass

                stop = asyncio.create_task(stop_remote())
                try:
                    await asyncio.wait_for(asyncio.shield(stop), 4)
                except (TimeoutError, asyncio.CancelledError):
                    pass
    raise RuntimeError("文档沙箱未返回结果")
