"""Independent evaluation LLM; embedding calls remain on the indexing model."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx
from openai import APIConnectionError

from app.core.config import settings
from app.services.bailian import BailianService, ModelServiceError

logger = logging.getLogger(__name__)


def transient_model_failure(exc: ModelServiceError) -> bool:
    if exc.code in ("insufficient_quota", "AllocationQuota.FreeTierOnly"):
        return False
    if exc.status_code is not None:
        return exc.status_code in (408, 429, 500, 502, 503, 504)
    cause = exc.__cause__
    seen = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, (APIConnectionError, httpx.TransportError)):
            return True
        cause = cause.__cause__
    return False


class EvaluationLLM(BailianService):
    """Reuse request budgets, token accounting and output checks for evaluation."""

    @property
    def provider(self) -> str:
        return settings.EVALUATION_LLM_PROVIDER

    @property
    def model(self) -> str:
        return settings.EVALUATION_LLM_MODEL.strip() or (
            "mimo-v2.6-flash" if self.provider == "mimo" else settings.BAILIAN_CHAT_MODEL
        )

    def validate_configuration(self) -> None:
        if self.provider == "mimo" and not settings.MIMO_API_KEY.strip():
            raise RuntimeError("评测使用小米 MiMo，请先在后端配置 MIMO_API_KEY。")
        if self.provider == "bailian" and not settings.DASHSCOPE_API_KEY.strip():
            raise RuntimeError("评测使用百炼，请先在后端配置 DASHSCOPE_API_KEY。")

    async def chat(self, messages: list[dict[str, str]], **kwargs: Any) -> str:
        self.validate_configuration()
        kwargs["model"] = kwargs.get("model") or self.model
        retries = kwargs.pop("max_retries", None)
        retries = settings.EVALUATION_LLM_MAX_RETRIES if retries is None else retries
        if retries < 0:
            raise ValueError("max_retries 不能为负数")
        for attempt in range(retries + 1):
            started = time.monotonic()
            logger.info("模型请求开始：%s，单次总耗时上限 %s 秒%s", self.model,
                        settings.EVALUATION_LLM_REQUEST_TIMEOUT, "（重试）" if attempt else "")
            try:
                try:
                    # HTTPX's read timeout is per response chunk. Bound the whole
                    # attempt too; SDK and base-service retries stay disabled.
                    async with asyncio.timeout(settings.EVALUATION_LLM_REQUEST_TIMEOUT):
                        response = await super().chat(messages, max_retries=0, **kwargs)
                except TimeoutError as exc:
                    raise ModelServiceError("evaluation_request_timeout", 408) from exc
                logger.info("模型请求完成，用时 %.1f 秒", time.monotonic() - started)
                return response
            except ModelServiceError as exc:
                if attempt >= retries or not transient_model_failure(exc):
                    raise
                logger.warning("模型请求临时失败，用时 %.1f 秒，准备重试", time.monotonic() - started)
                await asyncio.sleep(2 ** attempt)

evaluation_llm = EvaluationLLM()
