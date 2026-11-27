"""Publisher confirms never hold row locks; dispatch leases survive crashes."""
import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from test_background_capacity import documents

from app.core.models import DocumentJob
from app.services import document_jobs as module
from app.services.document_jobs import DocumentJobs, enqueue_job


@pytest.mark.asyncio
async def test_slow_confirm_allows_consumer_claim_and_completion_without_regression(db, monkeypatch):
    monkeypatch.setattr(module, "AsyncSessionLocal", db)
    ids = await documents(db, [uuid.uuid4()], ["parse"])
    jobs = DocumentJobs()
    entered, release = asyncio.Event(), asyncio.Event()

    async def publish(payload):
        entered.set()
        await release.wait()

    monkeypatch.setattr(jobs.broker, "publish", publish)
    dispatch = asyncio.create_task(jobs.dispatch_once())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        token = await asyncio.wait_for(jobs.claim(ids[0], "parse", 1), 1)
        assert token
        async with db() as s:
            await jobs.complete_in_transaction(s, ids[0], "parse", 1, token)
            await s.commit()
        release.set()
        assert await dispatch == 1
        async with db() as s:
            row = await s.get(DocumentJob, (ids[0], "parse"))
            assert row.status == "completed" and row.dispatch_token is None
    finally:
        release.set()
        await asyncio.gather(dispatch, return_exceptions=True)


@pytest.mark.asyncio
async def test_concurrent_dispatchers_reserve_once_and_bound_network_parallelism(db, monkeypatch):
    monkeypatch.setattr(module, "AsyncSessionLocal", db)
    await documents(db, [uuid.uuid4()] * 12, ["parse"] * 12)
    jobs, other = DocumentJobs(), DocumentJobs()
    calls, active, peak = [], 0, 0
    four, release = asyncio.Event(), asyncio.Event()

    async def publish(payload):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        calls.append(payload)
        if active == 4:
            four.set()
        try:
            await release.wait()
        finally:
            active -= 1

    monkeypatch.setattr(jobs.broker, "publish", publish)
    monkeypatch.setattr(other.broker, "publish", publish)
    first = asyncio.create_task(jobs.dispatch_once())
    try:
        await asyncio.wait_for(four.wait(), 2)
        assert await asyncio.wait_for(other.dispatch_once(), 2) == 0
        release.set()
        assert await first == 12
        assert peak == 4 and len({p["document_id"] for p in calls}) == 12
    finally:
        release.set()
        await asyncio.gather(first, return_exceptions=True)


@pytest.mark.asyncio
async def test_publisher_crash_recovers_expired_reservation(db, monkeypatch):
    monkeypatch.setattr(module, "AsyncSessionLocal", db)
    ids = await documents(db, [uuid.uuid4()], ["parse"])
    jobs = DocumentJobs()
    entered = asyncio.Event()

    async def hang(payload):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(jobs.broker, "publish", hang)
    task = asyncio.create_task(jobs.dispatch_once())
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert await jobs.dispatch_once() == 0
    async with db() as s:
        row = await s.get(DocumentJob, (ids[0], "parse"))
        assert row.dispatch_token and row.attempts == 0
        row.dispatch_until = datetime.now(UTC) - timedelta(seconds=1)
        await s.commit()
    calls = []

    async def publish(payload):
        calls.append(payload)

    monkeypatch.setattr(jobs.broker, "publish", publish)
    assert await jobs.dispatch_once() == 1 and len(calls) == 1


@pytest.mark.asyncio
async def test_reset_generation_is_not_overwritten_by_old_confirm(db, monkeypatch):
    monkeypatch.setattr(module, "AsyncSessionLocal", db)
    ids = await documents(db, [uuid.uuid4()], ["parse"])
    jobs = DocumentJobs()

    async def publish(payload):
        async with db() as s:
            await enqueue_job(s, ids[0], "parse", reset=True)
            await s.commit()

    monkeypatch.setattr(jobs.broker, "publish", publish)
    assert await jobs.dispatch_once() == 1
    async with db() as s:
        row = await s.get(DocumentJob, (ids[0], "parse"))
        assert row.generation == 2 and row.status == "pending"
        assert row.dispatch_token is row.published_at is None
    assert await jobs.claim(ids[0], "parse", 1) is None


@pytest.mark.asyncio
async def test_failed_publish_commits_backoff_without_burning_execution_attempt(db, monkeypatch):
    monkeypatch.setattr(module, "AsyncSessionLocal", db)
    ids = await documents(db, [uuid.uuid4()], ["parse"])
    jobs = DocumentJobs()

    async def fail(payload):
        raise TimeoutError()

    monkeypatch.setattr(jobs.broker, "publish", fail)
    assert await jobs.dispatch_once() == 0
    async with db() as s:
        row = await s.get(DocumentJob, (ids[0], "parse"))
        assert row.status == "pending" and row.attempts == 0
        assert row.dispatch_token is None and row.next_attempt_at > datetime.now(UTC)
    assert await jobs.dispatch_once() == 0


@pytest.mark.asyncio
async def test_expired_dispatch_token_cannot_overwrite_new_reservation(db, monkeypatch):
    monkeypatch.setattr(module, "AsyncSessionLocal", db)
    ids = await documents(db, [uuid.uuid4()], ["parse"])
    jobs, other = DocumentJobs(), DocumentJobs()
    first_entered, second_entered = asyncio.Event(), asyncio.Event()
    first_release, second_release = asyncio.Event(), asyncio.Event()

    async def slow_first(payload):
        first_entered.set()
        await first_release.wait()

    async def slow_second(payload):
        second_entered.set()
        await second_release.wait()

    monkeypatch.setattr(jobs.broker, "publish", slow_first)
    monkeypatch.setattr(other.broker, "publish", slow_second)
    first = asyncio.create_task(jobs.dispatch_once())
    second = None
    try:
        await asyncio.wait_for(first_entered.wait(), 2)
        async with db() as s:
            row = await s.get(DocumentJob, (ids[0], "parse"))
            original = row.dispatch_token
            row.dispatch_until = datetime.now(UTC) - timedelta(seconds=1)
            await s.commit()
        second = asyncio.create_task(other.dispatch_once())
        await asyncio.wait_for(second_entered.wait(), 2)
        first_release.set()
        assert await first == 1
        async with db() as s:
            row = await s.get(DocumentJob, (ids[0], "parse"))
            assert row.dispatch_token not in (original, None) and row.status == "pending"
        second_release.set()
        assert await second == 1
    finally:
        first_release.set()
        second_release.set()
        await asyncio.gather(first, *([second] if second else []), return_exceptions=True)
