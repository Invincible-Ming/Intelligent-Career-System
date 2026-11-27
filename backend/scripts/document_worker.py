"""Run the document consumer separately from HTTP: python scripts/document_worker.py --kind parse/index."""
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
from app.core.models import DocumentJob
from app.services.bailian import bailian_service
from app.services.document_jobs import document_jobs, worker_concurrency
from app.services.local_models import close_local_models
from app.services.redis_pool import close_pool

logger = logging.getLogger("document_worker")


async def run(kind, ready_file=None):
    settings.validate_settings()
    if not settings.DOCUMENT_QUEUE_ENABLED:
        raise RuntimeError("请开启 DOCUMENT_QUEUE_ENABLED 后再启动 Worker")
    # Migrations belong to the separate administrative process, never consumers.
    # In particular, do not repeatedly acquire ALTER TABLE locks or open LangGraph's pool here.
    try:
        async with engine.connect() as connection:
            await connection.execute(select(DocumentJob.document_id).limit(0))
    except Exception:
        raise RuntimeError("文档任务表不可用，请先运行 deploy/migrate_database.py") from None
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for name in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(name, stopped.set)
    active = set()
    dispatcher = asyncio.create_task(document_jobs.dispatch_loop())

    async def consume(message):
        task = asyncio.current_task()
        active.add(task)
        try:
            await document_jobs.consume(message, expected_kind=kind)
        finally:
            active.discard(task)

    try:
        while not stopped.is_set():
            try:
                queue = await document_jobs.broker.connect(kind)
                consumer = await queue.consume(consume)
                if ready_file:
                    ready_file.parent.mkdir(parents=True, exist_ok=True)
                    ready_file.write_text(str(os.getpid()))
                logger.info("文档 Worker 已就绪，队列=%s，并发=%s", queue.name, worker_concurrency(kind))
                logger.info("文档全局执行上限=%s，每用户解析及索引合计上限=%s",
                    settings.DOCUMENT_PARSE_MAX_ACTIVE if kind == "parse" else settings.DOCUMENT_INDEX_MAX_ACTIVE,
                    settings.DOCUMENT_MAX_ACTIVE_PER_USER)
                await stopped.wait()  # Robust connection restores this consumer after a broker reconnect.
                await queue.cancel(consumer)
            except Exception as exc:
                logger.warning("队列暂不可用（%s），3 秒后重连", type(exc).__name__)
                try:
                    await asyncio.wait_for(stopped.wait(), 3)
                except TimeoutError:
                    pass
    finally:
        if ready_file:
            ready_file.unlink(missing_ok=True)
        dispatcher.cancel()
        await asyncio.gather(dispatcher, return_exceptions=True)
        for task in list(active):
            task.cancel()
        await asyncio.gather(*active, return_exceptions=True)
        await document_jobs.broker.close()
        await close_local_models()
        await bailian_service.close()
        await close_pool()
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kind", choices=("parse", "index"), required=True)
    parser.add_argument("--ready-file", type=Path)
    args = parser.parse_args()
    configure_logging(level=settings.LOG_LEVEL, json_output=settings.LOG_JSON)
    asyncio.run(run(args.kind, args.ready_file))
