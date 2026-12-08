"""Durable career task worker: python scripts/task_worker.py [--ready-file PATH]."""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

from app.core.config import settings
from app.core.database import engine
from app.core.logging_setup import configure_logging
from app.core.models import CareerPreparation, TaskCheckpoint, TaskWorkspace
from app.services.bailian import bailian_service
from app.services.local_models import close_local_models
from app.services.mcp_tools import mcp_service
from app.services.preparations import preparation_store
from app.services.redis_pool import close_pool
from app.services.task_events import WorkerWakeupListener
from app.services.task_runtime import TaskRuntime
from app.services.task_store import task_store
from app.services.task_workspace import workspace_store
from app.services.workspace_runtime import export_workspace

logger = logging.getLogger("career_worker")


async def run(ready_file=None):
    settings.validate_settings()
    # The independent administrative migration process owns DDL, never consumers.
    async with engine.connect() as connection:
        await connection.execute(select(TaskCheckpoint.run_id).limit(0))
        await connection.execute(select(TaskWorkspace.run_id).limit(0))
        await connection.execute(select(CareerPreparation.id).limit(0))
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for name in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(name, stopped.set)
    active = set()
    exports = set()
    def finished(task):
        active.discard(task)
        exports.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.error("长任务清理失败（%s）", type(task.exception()).__name__)
    await mcp_service.initialize()
    if ready_file:
        ready_file.parent.mkdir(parents=True, exist_ok=True)
        ready_file.write_text(str(os.getpid()))
    logger.info("长任务 Worker 已就绪，进程并发=%s，全局并发上限=%s", settings.TASK_WORKER_CONCURRENCY,
                settings.MOBILE_JOB_MAX_WORKERS)
    logger.info("后台排队及执行总上限=%s，单用户上限=%s", settings.TASK_MAX_OUTSTANDING,
                settings.TASK_MAX_OUTSTANDING_PER_USER)
    try:
        async with WorkerWakeupListener() as wakeup:
            while not stopped.is_set():
                try:
                    await task_store.recover()
                    try:
                        await preparation_store.advance_batch()
                    except Exception as exc:
                        # A broken composite coordinator must not starve ordinary jobs.
                        logger.warning("组合任务协调暂不可用（%s）", type(exc).__name__)
                    # One short-lived export per Worker. Does not consume model slots.
                    if not exports:
                        claim = await workspace_store.claim_next()
                        if claim:
                            task = asyncio.create_task(export_workspace(claim))
                            exports.add(task)
                            task.add_done_callback(finished)
                    while len(active) < settings.TASK_WORKER_CONCURRENCY and not stopped.is_set():
                        claim = await task_store.claim_next()
                        if claim is None:
                            break
                        task = asyncio.create_task(TaskRuntime(claim).execute())
                        active.add(task)
                        task.add_done_callback(finished)
                    await wakeup.wait(stopped, settings.TASK_WORKER_POLL_SECONDS)
                except TimeoutError:
                    pass
                except Exception as exc:
                    logger.warning("后台队列暂不可用（%s），稍后继续领取", type(exc).__name__)
                    try:
                        await asyncio.wait_for(stopped.wait(), settings.TASK_WORKER_POLL_SECONDS)
                    except TimeoutError:
                        pass
    finally:
        if ready_file:
            ready_file.unlink(missing_ok=True)
        for task in list(active | exports):
            task.cancel()
        await asyncio.gather(*active, *exports, return_exceptions=True)
        await mcp_service.close()
        await close_local_models()
        await bailian_service.close()
        await close_pool()
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ready-file", type=Path)
    args = parser.parse_args()
    configure_logging(level=settings.LOG_LEVEL, json_output=settings.LOG_JSON)
    asyncio.run(run(args.ready_file))
