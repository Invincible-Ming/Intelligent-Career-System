"""Request-wide budgets, including streams and parallel agent calls."""
from __future__ import annotations

import asyncio
import json
import time
from contextvars import ContextVar
from dataclasses import dataclass

from langchain_core.callbacks import BaseCallbackHandler

from app.core.config import settings
from app.services.credits import InsufficientCredits


class BudgetExceeded(BaseException):
    """Must not be swallowed by broad Exception-based retries/fallbacks."""


class ModelBudgetCallback(BaseCallbackHandler):
    raise_error = True
    run_inline = True

    def on_tool_start(self, serialized, input_str, **kwargs):
        charge_model_call()

    def on_chat_model_start(self, serialized, messages, **kwargs):
        charge_model_call()
        validate_model_input([{'content': message.content} for batch in messages for message in batch])


class RequestBodyTooLarge(Exception):
    pass


@dataclass
class InvocationBudget:
    deadline: float
    max_calls: int
    calls: int = 0
    model_timeout: float | None = None

    def charge(self):
        if time.monotonic() >= self.deadline:
            raise BudgetExceeded("本次操作已达到总耗时上限")
        if self.calls >= self.max_calls:
            raise BudgetExceeded(
                f"本次操作已达到模型调用次数上限（{self.max_calls} 次），请稍后重试或拆分任务"
            )
        self.calls += 1


invocation_budget: ContextVar[InvocationBudget | None] = ContextVar("invocation_budget", default=None)
# 当前请求的操作者是否管理员（由认证依赖注入）；管理员不限模型调用次数。
operation_actor_is_admin: ContextVar[bool] = ContextVar("operation_actor_is_admin", default=False)


def set_operation_actor(*, is_admin: bool) -> None:
    operation_actor_is_admin.set(is_admin)


def model_request_timeout():
    budget = invocation_budget.get()
    ceiling = budget.model_timeout if budget and budget.model_timeout is not None else settings.MODEL_TIMEOUT
    if budget is not None:
        return max(.001, min(ceiling, budget.deadline - time.monotonic()))
    return ceiling


def charge_model_call():
    # 管理员操作不限模型调用次数（总耗时上限仍然生效）。
    if operation_actor_is_admin.get():
        return
    budget = invocation_budget.get()
    if budget is not None:
        budget.charge()


def check_operation_deadline():
    budget = invocation_budget.get()
    if budget is not None and time.monotonic() >= budget.deadline:
        raise BudgetExceeded('本次操作已达到总耗时上限')


def message_cost(message):
    # Provider tokenizer is not distributed with this project. UTF-8 bytes
    # plus envelope overhead provide a deliberately conservative text budget.
    return len(message.get("content", "").encode("utf-8")) + 32


def bound_history(messages, system_prompt, budget=None):
    ceiling = budget or settings.CHAT_CONTEXT_BUDGET
    system = {"role": "system", "content": system_prompt}
    if not messages or messages[-1]["role"] != "user":
        raise ValueError("对话必须以当前用户输入结束")
    latest = messages[-1]
    spent = message_cost(system) + message_cost(latest)
    if spent > ceiling:
        raise ValueError("当前输入超过上下文预算，请缩短内容")
    selected = [latest]
    # Only retain whole user/assistant turns; never take instructions from
    # a persisted system/tool role or leave an orphan assistant message.
    index = len(messages) - 2
    while index >= 1:
        assistant, user = messages[index], messages[index - 1]
        if assistant["role"] != "assistant" or user["role"] != "user":
            index -= 1
            continue
        cost = message_cost(user) + message_cost(assistant)
        if spent + cost > ceiling:
            break
        selected[0:0] = [user, assistant]
        spent += cost
        index -= 2
    return [system, *selected]


def validate_model_input(messages):
    text_cost = sum(message_cost(message) for message in messages if isinstance(message.get("content"), str))
    if text_cost > settings.MODEL_INPUT_BUDGET:
        raise BudgetExceeded("模型输入超过预算，请缩短资料")


def document_text_write(path):
    prefix = settings.API_PREFIX + "/documents/"
    parts = path[len(prefix):].split("/") if path.startswith(prefix) else []
    return path == prefix + "job-description" or (len(parts) == 2 and bool(parts[0]) and parts[1] == "content")


def operation_timeout(path):
    prefix = settings.API_PREFIX
    if (path in (f"{prefix}/chat/speech", f"{prefix}/interview-sessions/voice-preview")
            or (path.startswith(f"{prefix}/interview-sessions/") and path.endswith('/speech'))):
        return speech_timeout()
    if (path == f"{prefix}/chat/transcribe"
            or (path.startswith(f"{prefix}/interview-sessions/") and path.endswith('/transcribe'))):
        return settings.ASR_TIMEOUT + settings.LOCAL_INFERENCE_QUEUE_TIMEOUT + settings.LOCAL_INFERENCE_HANDOFF_TIMEOUT + 15
    if path.startswith(f"{prefix}/interview-sessions"):
        return settings.MOCK_INTERVIEW_TIMEOUT
    if path == f"{prefix}/chat/completions":
        return settings.CHAT_TOTAL_TIMEOUT
    if path in (f"{prefix}/documents/upload", f"{prefix}/documents/batch-upload") or document_text_write(path) or document_retry(path):
        return settings.UPLOAD_TOTAL_TIMEOUT
    if path == f"{prefix}/match" or path.startswith(f"{prefix}/match/"):
        return settings.MATCH_TOTAL_TIMEOUT
    if path in (f"{prefix}/interview", f"{prefix}/learning-plan"):
        return settings.PLAN_TOTAL_TIMEOUT
    if path in (f"{prefix}/knowledge/wiki/compile", f"{prefix}/knowledge/wiki/lint"):
        return settings.KNOWLEDGE_INDEX_TIMEOUT
    if path.startswith(f"{prefix}/evaluation"):
        return settings.ANALYSIS_TOTAL_TIMEOUT
    return settings.API_TOTAL_TIMEOUT


def speech_timeout():
    """Leave time for admission and native-process cleanup outside synthesis."""
    return (settings.QWEN_TTS_TIMEOUT + settings.LOCAL_INFERENCE_QUEUE_TIMEOUT
            + settings.LOCAL_INFERENCE_HANDOFF_TIMEOUT + 15 if settings.TTS_PROVIDER == 'qwen'
            else settings.MIMO_TTS_TIMEOUT + 15)


def heavy_operation(path, method):
    if path == settings.API_PREFIX + '/chat/transcribe':
        return method == 'POST'
    if path == settings.API_PREFIX + '/interview-sessions' or path.startswith(settings.API_PREFIX + '/interview-sessions/'):
        return method == 'POST' and path.endswith(('/answers', '/answers/stream', '/transcribe'))
    if method == "PUT" and document_text_write(path):
        return True
    return method == "POST" and (document_retry(path) or path.startswith(tuple(settings.API_PREFIX + suffix for suffix in
                                                      ("/chat/completions", "/documents/upload", "/documents/batch-upload", "/documents/job-description", "/search", "/match",
                                                       "/interview", "/learning-plan", "/evaluation/experiments",
                                                       "/knowledge/index/retry"))))


def document_retry(path):
    return path.startswith(settings.API_PREFIX + "/documents/") and path.endswith("/retry")


class SecurityLimitsMiddleware:
    """ASGI-level deadline wraps the entire response, including SSE bodies."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        limit = (settings.max_upload_size_bytes + 65536 if path == settings.API_PREFIX + "/documents/upload"
                 else settings.JSON_BODY_MAX_BYTES)
        if path == settings.API_PREFIX + '/documents/batch-upload':
            limit = settings.DOCUMENT_BATCH_TOTAL_MAX_MB * 1024**2 + 1024**2
        if (path == settings.API_PREFIX + '/chat/transcribe'
                or (path.startswith(settings.API_PREFIX + '/interview-sessions/') and path.endswith('/transcribe'))):
            limit = settings.ASR_MAX_UPLOAD_MB * 1024**2 + 65536
        if document_text_write(path):
            # JSON can escape a non-BMP character as two six-byte surrogate escapes.
            limit = min(settings.max_upload_size_bytes,
                        max(limit, (settings.MAX_DOCUMENT_TEXT_CHARS + 200) * 12 + 4096))
        started = ended = disconnected = False
        headers = dict(scope.get("headers", []))
        try:
            declared = int(headers.get(b"content-length", b"0"))
            if declared < 0:
                raise ValueError()
        except ValueError:
            from starlette.responses import JSONResponse
            return await JSONResponse({"detail": "非法请求长度"}, status_code=400)(scope, receive, send)
        if declared > limit:
            from starlette.responses import JSONResponse
            return await JSONResponse({"detail": "请求体超过大小限制"}, status_code=413)(scope, receive, send)
        consumed = 0

        async def bounded_receive():
            nonlocal consumed, disconnected
            message = await receive()
            if message["type"] == "http.request":
                consumed += len(message.get("body", b""))
                if consumed > limit:
                    raise RequestBodyTooLarge()
            elif message["type"] == "http.disconnect":
                disconnected = True
            return message

        async def tracked_send(message):
            nonlocal started, ended
            if message["type"] == "http.response.start":
                started = True
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                ended = True
            await send(message)

        timeout = operation_timeout(path)
        is_match = path == settings.API_PREFIX + "/match" or path.startswith(settings.API_PREFIX + "/match/")
        is_plan = path in (settings.API_PREFIX + "/interview", settings.API_PREFIX + "/learning-plan")
        token = invocation_budget.set(InvocationBudget(
            time.monotonic() + timeout, settings.MAX_MODEL_CALLS_PER_OPERATION,
            model_timeout=settings.MATCH_MODEL_TIMEOUT if is_match else settings.PLAN_MODEL_TIMEOUT if is_plan else None,
        ))
        try:
            try:
                async with asyncio.timeout(timeout):
                    await self.app(scope, bounded_receive, tracked_send)
            except BaseException as failure:
                def find_limit(error):
                    if isinstance(error, (TimeoutError, BudgetExceeded, InsufficientCredits)):
                        return error
                    if isinstance(error, BaseExceptionGroup):
                        leaves = [find_limit(child) for child in error.exceptions]
                        return next((leaf for leaf in leaves if leaf is not None), None)
                    return None

                exc = find_limit(failure)
                if exc is None:
                    raise
                message = "本次操作超过总耗时限制，请稍后重试" if isinstance(exc, TimeoutError) else str(exc)
                if ended or disconnected:
                    return
                if not started:
                    from starlette.responses import JSONResponse
                    status = 402 if isinstance(exc, InsufficientCredits) else 504 if isinstance(exc,
                                                                                                TimeoutError) else 429
                    await JSONResponse({"detail": message}, status_code=status)(
                        scope, receive, send)
                else:
                    if path == settings.API_PREFIX + "/chat/completions":
                        error_type = ("insufficient_credits" if isinstance(exc, InsufficientCredits) else
                                      "operation_timeout" if isinstance(exc, TimeoutError) else "operation_limit")
                        body = "data: " + json.dumps({"error": {"message": message, "type": error_type}},
                                                     ensure_ascii=False) + "\n\ndata: [DONE]\n\n"
                    else:
                        body = "event: error\ndata: " + json.dumps({"message": message}, ensure_ascii=False) + "\n\n"
                    await send({"type": "http.response.body", "body": body.encode(), "more_body": False})
        finally:
            invocation_budget.reset(token)
