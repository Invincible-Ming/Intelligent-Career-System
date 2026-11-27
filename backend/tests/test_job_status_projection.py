"""Status polling is a nonlocking, input-free read of a consistent snapshot."""
import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import event, select
from test_task_worker import seed

from app.core.models import MobileJob
from app.services.mobile_job_store import INTERRUPTED, MobileJobStore


@pytest.mark.asyncio
async def test_status_read_does_not_wait_for_writer_or_fetch_inputs(db):
    store, owner, other, payload = await seed(db)
    identifier = uuid.uuid4()
    await store.enqueue(owner, identifier, "match", payload)
    statements = []
    async with db() as writer:
        await writer.scalar(select(MobileJob).where(MobileJob.owner_id == owner,
            MobileJob.client_request_id == identifier).with_for_update())
        engine = writer.bind.sync_engine
        def capture(conn, cursor, statement, parameters, context, many):
            statements.append(statement)
        event.listen(engine, "before_cursor_execute", capture)
        try:
            async with asyncio.timeout(1):
                result = await store.load(owner, identifier)
        finally:
            event.remove(engine, "before_cursor_execute", capture)
    assert result["status"] == "queued" and result["result"] is None
    assert "payload" not in result and "lease_token" not in result
    assert len(statements) == 1
    assert "FOR UPDATE" not in statements[0] and "SET LOCAL" not in statements[0]
    assert "payload IS NOT NULL" in statements[0]  # only tests existence, never loads JSON inputs
    with pytest.raises(HTTPException) as failure:
        await store.load(other, identifier)
    assert failure.value.status_code == 404


@pytest.mark.asyncio
async def test_running_status_omits_result_but_terminal_status_returns_saved_report(db):
    store, owner, _, payload = await seed(db)
    identifier = uuid.uuid4()
    await store.enqueue(owner, identifier, "match", payload)
    async with db() as s:
        row = await s.get(MobileJob, (owner, identifier))
        row.status, row.result = "running", {"large_report": "x" * 50000}
        await s.commit()
    assert (await store.load(owner, identifier))["result"] is None
    async with db() as s:
        row = await s.get(MobileJob, (owner, identifier))
        row.status = "completed"
        await s.commit()
    assert len((await store.load(owner, identifier))["result"]["large_report"]) == 50000


@pytest.mark.asyncio
async def test_legacy_expiry_is_projected_without_mutating_job(db):
    store, owner, _, payload = await seed(db)
    identifier = uuid.uuid4()
    await store.enqueue(owner, identifier, "match", payload)
    async with db() as s:
        row = await s.get(MobileJob, (owner, identifier))
        row.status, row.payload = "running", None
        row.lease_until = datetime.now(UTC) - timedelta(minutes=1)
        await s.commit()
    result = await MobileJobStore(db).load(owner, identifier)
    assert result["status"] == "failed" and result["error"] == INTERRUPTED
    async with db() as s:
        row = await s.get(MobileJob, (owner, identifier))
        assert row.status == "running"
