"""Public answer deltas and observable tool progress, never provider reasoning."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import aclosing
from copy import deepcopy

import anyio

from app.core.config import settings
from app.core.limits import BudgetExceeded

logger = logging.getLogger(__name__)
STREAM_HEARTBEAT_SECONDS = 5.0
STREAM_POLL_SECONDS = .25


async def stream_with_heartbeats(source):
    """One producer task owns the entire upstream iterator/context lifetime.

    A bounded queue applies backpressure. Waiting for an event never cancels
    upstream inference; closing the stream cancels and joins that producer.
    """
    queue = asyncio.Queue(maxsize=8)

    async def produce():
        async with aclosing(source):
            async for event in source:
                await queue.put(event)

    producer = asyncio.create_task(produce())
    waiting = asyncio.create_task(queue.get())
    last_sent = time.monotonic()
    try:
        while True:
            done, _ = await asyncio.wait({producer, waiting}, timeout=STREAM_POLL_SECONDS,
                                         return_when=asyncio.FIRST_COMPLETED)
            if waiting in done:
                event = waiting.result()
                waiting = None
                yield event
                last_sent = time.monotonic()
                if producer.done() and queue.empty():
                    break
                waiting = asyncio.create_task(queue.get())
            elif producer in done and queue.empty():
                break
            elif not done:
                yield {'kind': 'idle'}
                if time.monotonic() - last_sent >= STREAM_HEARTBEAT_SECONDS:
                    yield {'kind': 'heartbeat'}
                    last_sent = time.monotonic()
        await producer  # Preserve upstream exceptions and shared budget signals.
    finally:
        tasks = [task for task in (waiting, producer) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        with anyio.CancelScope(shield=True):
            try:
                async with asyncio.timeout(3):
                    await asyncio.gather(*tasks, return_exceptions=True)
            except (TimeoutError, asyncio.CancelledError):
                logger.warning('对话上游流清理未完成，将依靠执行租约与结算回收')


def public_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        )
    return ""


async def stream_agent_reply(agent, messages, config, evidence):
    """Merge token events with completed-node events without replaying text.

    A model can emit ordinary assistant text before deciding to use a tool.
    Retract that provisional text when the tool call arrives, then stream the
    next answer turn. Tool arguments and reasoning blocks are not public text.
    """
    emitted = ""
    turn = None
    calling_tools = False
    stream = agent.astream({"messages": messages}, config=config, stream_mode=["messages", "updates"])
    try:
        async for record in stream:
            mode, payload = record if isinstance(record, tuple) and len(record) == 2 else ("updates", record)
            if mode == "messages":
                message, meta = payload
                if meta.get("langgraph_node") != "agent" or getattr(message, "type", "") not in (
                    "AIMessageChunk",
                    "ai",
                ):
                    continue
                identifier = getattr(message, "id", None) or meta.get("langgraph_step")
                if identifier is not None and identifier != turn:
                    turn, emitted, calling_tools = identifier, "", False
                tool_chunks = (
                    getattr(message, "tool_call_chunks", None)
                    or getattr(message, "tool_calls", None)
                    or (getattr(message, "additional_kwargs", None) or {}).get("tool_calls")
                )
                if tool_chunks:
                    calling_tools = True
                    if emitted:
                        yield {"kind": "replace", "text": ""}
                        emitted = ""
                text = public_text(getattr(message, "content", ""))
                if text and not calling_tools:
                    emitted += text
                    if len(emitted.encode()) > settings.CHAT_MAX_OUTPUT_TOKENS * 16:
                        raise BudgetExceeded("模型输出超过预算")
                    yield {"kind": "delta", "text": text}
                reason = (getattr(message, "response_metadata", None) or {}).get("finish_reason")
                if reason:
                    yield {"kind": "finish", "reason": reason}
            elif mode == "updates" and isinstance(payload, dict):
                for update in payload.values():
                    if not isinstance(update, dict):
                        continue
                    for message in update.get("messages", []):
                        evidence.observe(message)
                        kind = getattr(message, "type", "")
                        if kind == "tool":
                            yield {"kind": "activity", "stage": "organizing", "label": "资料已返回，我在整理回答…",
                                   "snapshot": deepcopy(evidence.snapshot())}
                        elif kind == "ai":
                            if getattr(message, "tool_calls", None):
                                if emitted:
                                    yield {"kind": "replace", "text": ""}
                                    emitted = ""
                                calling_tools = True
                                calls = getattr(message, "tool_calls", [])
                                names = {call.get("name") for call in calls}
                                label = (
                                    "我正在查资料库和你的文件…"
                                    if names == {"search_career_knowledge"}
                                    else "我正在搜索公开网页…"
                                    if names == {"search_web"}
                                    else "我正在打开网页，读取正文…"
                                    if names == {"fetch_web_page"}
                                    else "我正在翻阅工作区里的完整资料片段…"
                                    if names <= {"read_workspace_artifact", "grep_workspace_artifact"}
                                    else "我正在派生并行子任务分头调研…"
                                    if "delegate_research_subagents" in names
                                    else "我正在沙箱工作台生成并校验文档排版…"
                                    if "sandbox_workspace_document" in names
                                    else "我正在查询相关资料…"
                                )
                                yield {"kind": "activity", "stage": "lookup", "label": label,
                                       "snapshot": deepcopy(evidence.snapshot())}
                            else:
                                text = public_text(getattr(message, "content", ""))
                                if len(text.encode()) > settings.CHAT_MAX_OUTPUT_TOKENS * 16:
                                    raise BudgetExceeded("模型输出超过预算")
                                if text.startswith(emitted):
                                    suffix = text[len(emitted) :]
                                    if suffix:
                                        emitted = text
                                        yield {"kind": "delta", "text": suffix}
                                elif text != emitted:
                                    emitted = text
                                    yield {"kind": "replace", "text": text}
                                reason = (getattr(message, "response_metadata", None) or {}).get(
                                    "finish_reason"
                                ) or "stop"
                                yield {"kind": "finish", "reason": reason}
    finally:
        with anyio.CancelScope(shield=True):
            try:
                async with asyncio.timeout(3):
                    await stream.aclose()
            except Exception:
                logger.debug("对话增量流清理未完成")
