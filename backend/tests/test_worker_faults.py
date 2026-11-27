"""Kill/restart actual Python workers; provider outputs and charges stay in an isolated DB."""
import asyncio
import sys
import uuid
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from test_preparations import advance, plan_payload
from test_task_worker import expire, nodes, seed

from app.core.models import CreditEntry, MobileJob
from app.services.execution_tracing import trace_view
from app.services.preparations import PreparationStore
from app.services.task_runtime import TaskRuntime


async def start(db, mode):
    schema = db.kw['bind'].get_execution_options()['schema_translate_map'][None]
    script = Path(__file__).parent / 'fixtures/worker_faults.py'
    return await asyncio.create_subprocess_exec(sys.executable, '-c',
        "import runpy,sys;sys.path.insert(0,'.');runpy.run_path(sys.argv.pop(1),run_name='__main__')",
        str(script), schema, mode, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)


async def marker(process, value):
    line = await asyncio.wait_for(process.stdout.readline(), 20)
    assert line == value + b'\n', f'Unexpected worker marker (exit={process.returncode})'


async def stop(process):
    if process.returncode is None:
        process.kill()
    await asyncio.wait_for(process.communicate(), 10)


async def ledger_count(db):
    async with db() as s:
        return await s.scalar(select(func.count()).select_from(CreditEntry).where(
            CreditEntry.kind == 'usage', CreditEntry.status == 'settled'))


@pytest.mark.asyncio
async def test_actual_worker_kill_then_new_process_reuses_completed_paid_receipts(db):
    store, owner, _, payload = await seed(db)
    identifier = uuid.uuid4()
    initial = await store.enqueue(owner, identifier, 'match', payload)
    process = await start(db, 'saved')
    try:
        await marker(process, b'CHECKPOINT_SAVED')
        assert await ledger_count(db) == 2
    finally:
        await stop(process)
    await expire(db, owner, identifier)
    await store.recover()
    next_process = await start(db, 'finish')
    try:
        await marker(next_process, b'WORKER_FINISHED')
        await asyncio.wait_for(next_process.wait(), 10)
        assert next_process.returncode == 0
    finally:
        await stop(next_process)
    assert (await store.load(owner, identifier))['status'] == 'completed'
    assert await ledger_count(db) == 4  # Two extraction calls reused; only match and verify are new.
    async with db() as s:
        trace = await trace_view(s, owner, 'run:' + initial['run_id'])
        assert sum(span['cache_hit'] for span in trace['spans']) == 2


@pytest.mark.asyncio
async def test_settled_but_uncheckpointed_call_stops_until_explicit_cost_consent(db):
    store, owner, _, payload = await seed(db)
    identifier = uuid.uuid4()
    await store.enqueue(owner, identifier, 'match', payload)
    process = await start(db, 'uncertain')
    try:
        await marker(process, b'MODEL_SETTLED')
    finally:
        await stop(process)
    await expire(db, owner, identifier)
    await store.recover()
    assert (await store.load(owner, identifier))['failure_code'] == 'uncertain'
    assert await store.claim_next() is None
    with pytest.raises(HTTPException):
        await store.retry(owner, identifier)
    assert await ledger_count(db) == 3
    await store.retry(owner, identifier, accept_repeat_cost=True)
    process = await start(db, 'finish')
    try:
        await marker(process, b'WORKER_FINISHED')
    finally:
        await stop(process)
    assert (await store.load(owner, identifier))['status'] == 'completed'
    assert await ledger_count(db) == 5  # The uncertain match repeats only after consent.


@pytest.mark.asyncio
async def test_actual_worker_observes_user_cancel_and_cannot_publish_success(db):
    store, owner, _, payload = await seed(db)
    identifier = uuid.uuid4()
    await store.enqueue(owner, identifier, 'match', payload)
    process = await start(db, 'cancel')
    try:
        await marker(process, b'MODEL_SETTLED')
        await store.load(owner, identifier, cancel=True)
        await marker(process, b'WORKER_FINISHED')
    finally:
        await stop(process)
    assert (await store.load(owner, identifier))['status'] == 'cancelled'
    assert await store.claim_next() is None
    async with db() as s:
        row = await s.get(MobileJob, (owner, identifier))
        assert row.cancel_requested and not row.result


@pytest.mark.asyncio
async def test_actual_review_process_kill_releases_parent_lock_and_rejoins_committed_child(db, monkeypatch):
    child, owner, _, payload = await seed(db)
    nodes(monkeypatch, valid=False)
    store, identifier = PreparationStore(db), uuid.uuid4()
    await store.create(owner, identifier, plan_payload(payload))
    await advance(db, store, identifier)
    await TaskRuntime(await child.claim_next(), child).execute()
    paused = await advance(db, store, identifier)
    original = paused['stages'][0]['job_id']
    process = await start(db, 'resume-commit')
    try:
        await marker(process, b'REVIEW_COMMITTED')
    finally:
        await stop(process)
    recovered = await advance(db, store, identifier)
    assert recovered['status'] == 'running' and recovered['stages'][0]['job_id'] != original
    assert recovered['stages'][0]['status'] == 'queued'
    async with db() as s:
        assert await s.scalar(select(func.count()).select_from(MobileJob)) == 2
