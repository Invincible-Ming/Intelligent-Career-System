"""Durable mobile jobs execute the existing authorized API, without persisting tokens.

PostgreSQL owns idempotency, progress and execution leases. Redis eviction or
restart cannot admit a second execution. Interrupted work is never auto-replayed.
"""
from __future__ import annotations

import asyncio
import codecs
import contextvars
import hashlib
import json
import logging
from uuid import UUID

import anyio
import httpx
from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.services.mobile_job_store import (
    INTERRUPTED,
    STOPPED,
    MobileCancelRequested,
    MobileJobStore,
)

HEARTBEAT_SECONDS = 3
JOB_REQUEST_TIMEOUT_SECONDS = 3600.0
logger = logging.getLogger(__name__)
PATHS = {"match": "/match/stream", "resume": "/match/stream/resume",
         "interview": "/interview", "learning": "/learning-plan"}
_tasks: dict[str, asyncio.Task] = {}
job_store = MobileJobStore()


def job_key(owner: UUID, identifier: UUID) -> str:
    # Also identifies legacy Redis records during the one-way upgrade.
    return f"mobile-job:v1:{owner}:{identifier}"


class EventDecoder:
    """UTF-8 and SSE frames may both be split at arbitrary byte boundaries."""
    def __init__(self):
        self.decoder = codecs.getincrementaldecoder("utf-8")()
        self.buffer = ""

    def feed(self, data: bytes):
        self.buffer += self.decoder.decode(data)
        self.buffer = self.buffer.replace("\r\n", "\n")
        events = []
        while "\n\n" in self.buffer:
            frame, self.buffer = self.buffer.split("\n\n", 1)
            event, parts = "message", []
            for line in frame.splitlines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                if line.startswith("data:"):
                    parts.append(line[5:].lstrip())
            if parts:
                try:
                    value = json.loads("\n".join(parts))
                except ValueError:
                    continue
                if isinstance(value, dict):
                    events.append((event, value))
        if len(self.buffer) > 2_000_000:
            raise ValueError("Stream frame too large")
        return events


def unavailable():
    return HTTPException(503, "任务服务暂不可用，请使用原请求编号重试或查看任务历史")


async def load_job(owner: UUID, identifier: UUID):
    try:
        return await job_store.load(owner, identifier)
    except (SQLAlchemyError, TimeoutError):
        raise unavailable() from None


async def start_job(*, app, owner: UUID, identifier: UUID, kind: str, payload: dict, token: str):
    if kind not in PATHS:
        raise HTTPException(422, "未知任务类型")
    signature = hashlib.sha256(json.dumps([kind, payload], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    try:
        state, execution = await job_store.admit(owner, identifier, kind, signature)
    except (SQLAlchemyError, TimeoutError):
        # A lost COMMIT acknowledgement is not permission to try a new ID.
        raise unavailable() from None
    if execution is not None:
        key = job_key(owner, identifier)
        task = asyncio.create_task(execute_job(app, owner, identifier, execution, kind, payload, token),
                                   context=contextvars.Context())
        _tasks[key] = task

        def finished(done):
            if _tasks.get(key) is done:
                _tasks.pop(key, None)
            if not done.cancelled() and done.exception() is not None:
                logger.error("小程序任务清理失败（%s）", type(done.exception()).__name__)
        task.add_done_callback(finished)
    return state


async def execute_job(app, owner, identifier, execution, kind, payload, token):
    decoder = EventDecoder()
    main_task = asyncio.current_task()
    status = 0
    interruption = "cancelled"
    outcome = {"status": "failed", "error": INTERRUPTED}

    async def heartbeat():
        nonlocal interruption
        try:
            while True:
                await asyncio.sleep(HEARTBEAT_SECONDS)
                await job_store.renew(owner, identifier, execution)
        except MobileCancelRequested:
            main_task.cancel()
        except Exception as exc:
            interruption = "failed"
            logger.warning("小程序任务续租失败，停止执行（%s）job_id=%s", type(exc).__name__, identifier)
            main_task.cancel()

    async def observed(scope, receive, send):
        async def capture(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            if message["type"] == "http.response.body" and status < 400:
                for event, value in decoder.feed(message.get("body", b"")):
                    fields = {}
                    if value.get("run_id") or value.get("thread_id"):
                        fields["run_id"] = str(value.get("run_id") or value["thread_id"])[:64]
                    if value.get("message"):
                        fields["message"] = str(value["message"])[:600]
                    if event in ("complete", "interrupt"):
                        fields.update(status="completed" if event == "complete" else "paused", result=value)
                    elif event == "error":
                        fields.update(status="failed", error=str(value.get("message") or "任务未完成，请查看进度或稍后重试")[:600])
                    if fields:
                        await job_store.progress(owner, identifier, execution, **fields)
            await send(message)
        await app(scope, receive, capture)

    watcher = None
    try:
        await job_store.progress(owner, identifier, execution, status="running", message={
            "learning": "正在生成学习计划…", "interview": "正在生成面试题与回答要点…",
        }.get(kind, "任务执行中…"))
        watcher = asyncio.create_task(heartbeat())
        # ASGITransport has no network timeout; bound the actual execution too.
        async with asyncio.timeout(JOB_REQUEST_TIMEOUT_SECONDS), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=observed), base_url="http://127.0.0.1:8000",
            timeout=JOB_REQUEST_TIMEOUT_SECONDS, trust_env=False,
        ) as client:
            response = await client.post(settings.API_PREFIX + PATHS[kind], json=payload,
                                         headers={"Authorization": "Bearer " + token})
        if response.is_error:
            try:
                detail = response.json().get("detail")
            except ValueError:
                detail = None
            outcome = {"status": "failed", "error": detail[:600] if isinstance(detail, str) else "操作未完成，请稍后重试"}
        elif kind in ("interview", "learning"):
            result = response.json()
            if result["status"] not in ("completed", "paused", "failed", "cancelled"):
                raise ValueError("Incomplete task response")
            outcome = {"status": result["status"], "run_id": str(result["run_id"])[:64],
                       "result": result, "message": "生成完成"}
        else:
            # Terminal SSE results are already durable; 200 alone is not success.
            outcome = {"status": "failed", "error": "执行结束但未收到完整结果，请查看任务历史"}
    except MobileCancelRequested:
        outcome = {"status": "cancelled", "error": STOPPED}
    except asyncio.CancelledError:
        outcome = {"status": interruption, "error": STOPPED if interruption == "cancelled" else INTERRUPTED}
    except Exception as exc:
        logger.warning("小程序任务执行中断（%s）job_id=%s", type(exc).__name__, identifier)
    finally:
        with anyio.CancelScope(shield=True):
            if watcher:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
            try:
                await job_store.finish(owner, identifier, execution, **outcome)
            except (Exception, asyncio.CancelledError) as exc:
                logger.warning("小程序任务状态未确认，保留原编号等待查询（%s）job_id=%s",
                               type(exc).__name__, identifier)


async def cancel_job(owner: UUID, identifier: UUID):
    try:
        return await job_store.load(owner, identifier, cancel=True)
    except (SQLAlchemyError, TimeoutError):
        raise unavailable() from None


async def close_mobile_jobs():
    tasks = list(_tasks.values())
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def import_legacy_jobs():
    """Best-effort one-way import of surviving pre-upgrade Redis records."""
    from redis.exceptions import RedisError

    from app.services.redis_pool import get_redis

    count, seen = 0, set()
    try:
        async with asyncio.timeout(8):
            redis = get_redis()
            async for raw in redis.scan_iter(match="mobile-job:v1:*", count=100):
                key = raw.decode() if isinstance(raw, bytes) else raw
                parts = key.split(":")
                if len(parts) not in (4, 5) or (len(parts) == 5 and parts[4] != "claim"):
                    continue
                try:
                    owner, identifier = UUID(parts[2]), UUID(parts[3])
                except ValueError:
                    continue
                if (owner, identifier) in seen:
                    continue
                seen.add((owner, identifier))
                base = job_key(owner, identifier)
                values = await redis.hgetall(base)
                record = {k.decode(): v.decode() for k, v in values.items()}
                signature = await redis.get(base + ":claim")
                signature = signature.decode() if signature else "0" * 64
                try:
                    record["result"] = json.loads(record.get("result") or "null")
                except ValueError:
                    record["result"] = None
                if record["result"] is not None and not isinstance(record["result"], dict):
                    record["result"] = None
                try:
                    await job_store.import_legacy(owner, identifier, signature, record)
                    count += 1
                except SQLAlchemyError:
                    logger.warning("旧小程序任务记录无法导入，保留 Redis 原记录")
    except (RedisError, TimeoutError):
        logger.info("旧小程序任务记录导入暂不可用，新任务使用 PostgreSQL")
    if count:
        logger.info("已保留 %s 条旧小程序任务记录，不自动重跑", count)
