"""Short HTTP requests enqueue durable work; no model execution or credentials live here."""
from __future__ import annotations

import asyncio
import json
import logging
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError

from app.services.task_store import task_store

logger = logging.getLogger(__name__)
job_store = task_store


def job_key(owner: UUID, identifier: UUID) -> str:
    return f"mobile-job:v1:{owner}:{identifier}"


def unavailable():
    return HTTPException(503, "任务服务暂不可用，请使用原请求编号重试或查看任务历史")


async def load_job(owner: UUID, identifier: UUID):
    try:
        return await job_store.load(owner, identifier)
    except (SQLAlchemyError, TimeoutError):
        raise unavailable() from None


async def start_job(*, owner: UUID, identifier: UUID, kind: str, payload: dict):
    if kind not in ("match", "resume", "interview", "learning"):
        raise HTTPException(422, "未知任务类型")
    try:
        return await job_store.enqueue(owner, identifier, kind, payload)
    except (SQLAlchemyError, TimeoutError):
        raise unavailable() from None


async def cancel_job(owner: UUID, identifier: UUID):
    try:
        return await job_store.load(owner, identifier, cancel=True)
    except (SQLAlchemyError, TimeoutError):
        raise unavailable() from None


async def close_mobile_jobs():
    # Compatibility for app shutdown. Work belongs to a separate worker now.
    pass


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
