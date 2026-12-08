"""Best-effort Redis Pub/Sub wakeups and reusable SSE state streaming."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any

import anyio
from redis.exceptions import RedisError

from app.services.redis_pool import get_redis

logger = logging.getLogger(__name__)

WORKER_WAKEUP_CHANNEL = "career:events:worker:wakeup"


def job_channel(owner_id: Any, job_id: Any) -> str:
    return f"career:events:job:{owner_id}:{job_id}"


def preparation_channel(owner_id: Any, prep_id: Any) -> str:
    return f"career:events:prep:{owner_id}:{prep_id}"


def execution_channel(owner_id: Any, execution_id: str) -> str:
    return f"career:events:execution:{owner_id}:{execution_id}"


def documents_channel(owner_id: Any) -> str:
    return f"career:events:docs:{owner_id}"


async def publish_event(channel: str, payload: str | dict[str, Any]) -> None:
    """Publish a lightweight notification; durable PostgreSQL remains authoritative."""
    data = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    try:
        await get_redis().publish(channel, data)
    except (RedisError, OSError, RuntimeError):
        pass


async def publish_worker_wakeup() -> None:
    await publish_event(WORKER_WAKEUP_CHANNEL, "wake")


async def publish_job_event(owner_id: Any, job_id: Any, state: dict[str, Any] | None = None) -> None:
    # Subscribers re-read the owned state, so the broker carries only wakeups.
    wake_job = publish_event(job_channel(owner_id, job_id), "changed")
    if state and state.get("run_id"):
        await asyncio.gather(wake_job, publish_execution_event(owner_id, f"run:{state['run_id']}"))
    else:
        await wake_job


async def publish_execution_event(owner_id: Any, execution_id: str) -> None:
    await publish_event(execution_channel(owner_id, execution_id), "changed")


async def publish_preparation_event(owner_id: Any, prep_id: Any, state: dict[str, Any] | None = None) -> None:
    payload = state if state is not None else {"id": str(prep_id)}
    await publish_event(preparation_channel(owner_id, prep_id), payload)


async def publish_document_event(owner_id: Any, document_id: Any, stage: str = "") -> None:
    await publish_event(documents_channel(owner_id), {"document_id": str(document_id), "stage": stage})


class WorkerWakeupListener:
    """Persistent Redis Pub/Sub listener with seamless polling fallback for task workers."""

    def __init__(self, channel: str = WORKER_WAKEUP_CHANNEL) -> None:
        self.channel = channel
        self._client = None
        self._pubsub = None
        self._subscribed = False

    async def __aenter__(self) -> WorkerWakeupListener:
        await self._connect()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def _connect(self) -> bool:
        if self._subscribed and self._pubsub is not None:
            return True
        await self.close()
        try:
            client = get_redis()
            pubsub = client.pubsub(ignore_subscribe_messages=True)
            await asyncio.wait_for(pubsub.subscribe(self.channel), timeout=1.0)
            self._client = client
            self._pubsub = pubsub
            self._subscribed = True
            return True
        except (RedisError, TimeoutError, OSError, RuntimeError):
            await self.close()
            return False

    async def wait(self, stopped: asyncio.Event, wait_seconds: float) -> None:
        """Sleep until stopped, a wakeup message arrives, or wait_seconds expires."""
        if stopped.is_set():
            return
        if not self._subscribed:
            await self._connect()
        if not self._subscribed or self._pubsub is None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stopped.wait(), wait_seconds)
            return

        async def next_message() -> None:
            while not stopped.is_set():
                msg = await self._pubsub.get_message(ignore_subscribe_messages=True, timeout=wait_seconds)
                if msg is not None:
                    # Drain queued bursts so claims run once per wave.
                    while await self._pubsub.get_message(ignore_subscribe_messages=True, timeout=0) is not None:
                        pass
                    return

        stop_task = asyncio.create_task(stopped.wait())
        msg_task = asyncio.create_task(next_message())
        try:
            done, _ = await asyncio.wait((stop_task, msg_task), timeout=wait_seconds, return_when=asyncio.FIRST_COMPLETED)
            if msg_task in done and not msg_task.cancelled() and msg_task.exception() is not None:
                await self.close()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stopped.wait(), min(wait_seconds, 0.5))
        finally:
            for task in (stop_task, msg_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(stop_task, msg_task, return_exceptions=True)

    async def close(self) -> None:
        pubsub, client = self._pubsub, self._client
        self._pubsub = self._client = None
        self._subscribed = False
        with anyio.CancelScope(shield=True):
            if pubsub is not None:
                with contextlib.suppress(Exception):
                    await pubsub.aclose()
            if client is not None:
                with contextlib.suppress(Exception):
                    await client.aclose(close_connection_pool=False)


async def _close_subscription(pubsub, client):
    with anyio.CancelScope(shield=True):
        if pubsub is not None:
            with contextlib.suppress(Exception):
                await pubsub.aclose()
        if client is not None:
            with contextlib.suppress(Exception):
                await client.aclose(close_connection_pool=False)


async def stream_state_events(
    channel: str | tuple[str, ...],
    fetch,
    is_terminal,
    *,
    heartbeat_seconds: float = 12.0,
    fallback_seconds: float | None = 1.5,
):
    """Yield SSE frames driven by Redis notifications, with safe periodic reconciliation."""
    client = None
    pubsub = None
    try:
        try:
            client = get_redis()
            pubsub = client.pubsub(ignore_subscribe_messages=True)
            channels = (channel,) if isinstance(channel, str) else channel
            await asyncio.wait_for(pubsub.subscribe(*channels), timeout=1.0)
        except (RedisError, TimeoutError, OSError, RuntimeError):
            await _close_subscription(pubsub, client)
            client = pubsub = None

        # Subscribe first so a commit between the initial read and the next wait
        # is captured. The periodic snapshot still covers missed notifications.
        latest = await fetch()
        last_encoded = json.dumps(latest, ensure_ascii=False, separators=(",", ":"))
        yield f"data: {last_encoded}\n\n"
        if is_terminal(latest):
            return

        while True:
            if pubsub is not None:
                try:
                    msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=heartbeat_seconds)
                    if msg is not None:
                        for _ in range(32):
                            if await pubsub.get_message(ignore_subscribe_messages=True, timeout=0) is None:
                                break
                except (RedisError, TimeoutError, OSError, RuntimeError):
                    await _close_subscription(pubsub, client)
                    client = pubsub = None
                    continue
            elif fallback_seconds is None:
                # The caller has an independent light polling fallback.
                return
            else:
                await asyncio.sleep(fallback_seconds)

            latest = await fetch()
            encoded = json.dumps(latest, ensure_ascii=False, separators=(",", ":"))
            if encoded != last_encoded:
                last_encoded = encoded
                yield f"data: {encoded}\n\n"
            elif pubsub is not None and msg is None:
                yield ": keep-alive\n\n"
            if is_terminal(latest):
                return
    finally:
        await _close_subscription(pubsub, client)
