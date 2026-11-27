"""Full-trace aggregates, fresh queue starts and batched timing publication."""
import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from test_task_worker import seed

from app.core.execution_context import ExecutionContext, execution_context
from app.core.models import ExecutionSpan, MobileJob
from app.services.execution_tracing import record_timings, trace_view
from app.services.local_inference import local_inference
from app.services.retrieval_trace import RetrievalTrace, retrieval_stage


@pytest.mark.asyncio
async def test_aggregate_includes_spans_beyond_display_cap_and_excludes_other_owner(db):
    _, owner, other, _ = await seed(db)
    root = 'run:' + uuid.uuid4().hex
    began = datetime.now(UTC) - timedelta(minutes=1)
    async with db() as s:
        s.add_all(ExecutionSpan(owner_id=owner, execution_id=root, name='model', kind='model', status='completed',
            duration_ms=10, started_at=began, ended_at=began + timedelta(milliseconds=10)) for _ in range(205))
        s.add(ExecutionSpan(owner_id=owner, execution_id=root, name='model', kind='model', status='completed',
            duration_ms=10000, started_at=began+timedelta(seconds=10), ended_at=began+timedelta(seconds=20)))
        s.add(ExecutionSpan(owner_id=other, execution_id=root, name='other-private', kind='model', status='completed',
            duration_ms=99999, started_at=began, ended_at=began))
        await s.commit()
        result = await trace_view(s, owner, root)
    assert len(result['spans']) == 200 and result['has_more']
    assert result['timing']['total_spans'] == 206
    assert result['timing']['groups'] == [{'kind': 'model', 'name': 'model', 'count': 206, 'timed_count': 206,
        'total_ms': 12050, 'average_ms': 58, 'max_ms': 10000, 'p95_ms': 10}]
    assert result['timing']['queue_ms'] is None and result['billing_status'] == 'unavailable'


@pytest.mark.asyncio
async def test_retry_queue_wait_uses_new_enqueue_time_not_original_job_age(db):
    store, owner, _, payload = await seed(db)
    identifier = uuid.uuid4()
    first = await store.enqueue(owner, identifier, 'match', payload)
    async with db() as s:
        row = await s.get(MobileJob, (owner, identifier))
        row.created_at = datetime.now(UTC) - timedelta(days=1)
        row.queued_at = datetime.now(UTC) - timedelta(seconds=2)
        await s.commit()
    claim = await store.claim_next()
    await store.failed(owner, identifier, claim['execution'], insufficient=True)
    await store.retry(owner, identifier)
    await store.claim_next()
    async with db() as s:
        spans = (await trace_view(s, owner, 'run:' + first['run_id']))['spans']
    queues = [row for row in spans if row['name'] == 'worker_queue']
    assert len(queues) == 2 and 1900 <= queues[0]['duration_ms'] < 5000
    assert queues[1]['duration_ms'] < 1000


@pytest.mark.asyncio
async def test_local_and_retrieval_timings_are_metadata_only_and_nested_in_owned_trace(db):
    _, owner, other, _ = await seed(db)
    context = ExecutionContext(owner, 'chat:' + str(uuid.uuid4()), uuid.uuid4())
    token = execution_context.set(context)
    try:
        async with local_inference('embedding', execution_seconds=5):
            await asyncio.sleep(.01)
        trace = RetrievalTrace()
        with trace.capture():
            async with retrieval_stage('vector'):
                await asyncio.sleep(.01)
        assert 'started_at' not in trace.rows[0]  # Public SSE remains JSON-ready.
        await record_timings(context, trace.timings)
    finally:
        execution_context.reset(token)
    async with db() as s:
        result = await trace_view(s, owner, context.execution_id)
        assert {r['name'] for r in result['spans']} == {'local_embedding_queue', 'local_embedding_handoff',
            'local_embedding_inference', 'retrieval_vector'}
        assert all(r['parent_id'] == str(context.span_id) for r in result['spans'])
        assert result['timing']['timed_spans'] == 4
        assert (await trace_view(s, other, context.execution_id))['timing']['total_spans'] == 0
