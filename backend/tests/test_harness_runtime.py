"""Execution identity, version changes and goal retention; all providers are simulated."""
import asyncio
import json
import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from test_task_worker import expire, nodes, seed

from app.agents import workflow
from app.core.config import settings
from app.core.models import ExecutionSpan, TaskCheckpoint
from app.core.task_contracts import TaskBrief
from app.services import credits
from app.services.credits import ModelCharge, billing_scope
from app.services.execution_manifest import capture_manifest
from app.services.execution_tracing import trace_span, trace_view
from app.services.task_memory import attach_task_memory, task_memory_context
from app.services.task_runtime import TaskRuntime


@pytest.mark.asyncio
async def test_version_change_stops_before_models_and_explicit_adoption_preserves_receipts(db, monkeypatch):
    store, owner, _, payload = await seed(db)
    counts = nodes(monkeypatch)
    identifier = uuid.uuid4()
    payload['task_brief'] = {'goal': '准备杭州 Agent 实习面试', 'constraints': ['不虚构项目指标'], 'success_criteria': ['说明项目取舍']}
    await store.enqueue(owner, identifier, 'match', payload)
    claim = await store.claim_next()
    runtime = TaskRuntime(claim, store)
    initial = await store.context(*runtime.identity)
    config = {'configurable': {'owner_id': str(owner), 'thread_id': str(claim['run_id'])}}
    await runtime.wrap('resume_agent', workflow.resume_agent)(initial, config)
    await runtime.wrap('jd_agent', workflow.jd_agent)(initial, config)
    await expire(db, owner, identifier)
    await store.recover()
    monkeypatch.setattr(settings, 'BAILIAN_CHAT_MODEL', 'fixture-new-model')
    await TaskRuntime(await store.claim_next(), store).execute()
    result = await store.load(owner, identifier)
    assert result['status'] == 'failed' and result['failure_code'] == 'configuration_changed'
    assert counts == {'resume': 1, 'jd': 1}
    with pytest.raises(HTTPException):
        await store.retry(owner, identifier)
    await store.retry(owner, identifier, accept_configuration_change=True)
    await TaskRuntime(await store.claim_next(), store).execute()
    assert (await store.load(owner, identifier))['status'] == 'completed'
    assert counts == {'resume': 1, 'jd': 1, 'match': 1, 'verify': 1}
    async with db() as s:
        checkpoint = await s.get(TaskCheckpoint, claim['run_id'])
        assert checkpoint.manifest['adoptions'][0]['completed_steps_preserved']
        assert checkpoint.manifest['models']['BAILIAN_CHAT_MODEL'] == 'fixture-new-model'
        assert checkpoint.memory['task_brief'] == payload['task_brief']
        trace = await trace_view(s, owner, 'run:' + str(claim['run_id']))
        assert sum(span['cache_hit'] for span in trace['spans']) >= 2


def test_manifest_contains_only_whitelisted_nonsecret_fields(monkeypatch):
    key = next(name for name in type(settings).model_fields if 'API_KEY' in name)
    monkeypatch.setattr(settings, key, 'secret-fixture-do-not-store')
    snapshot = capture_manifest('match')
    assert snapshot['fingerprint'] == capture_manifest('resume')['fingerprint']
    assert 'secret-fixture-do-not-store' not in json.dumps(snapshot)
    assert all('KEY' not in name and 'PATH' not in name and 'URL' not in name for name in snapshot['models'])


def test_structured_goal_remains_independent_of_compaction_and_rejects_extra_authority():
    brief = TaskBrief(goal='准备实习面试', constraints=['不虚构指标'], success_criteria=['给出证据'])
    token = task_memory_context.set({'task_brief': brief.model_dump(), 'goal': brief.goal, 'completed_steps': ['提取简历']})
    try:
        prompt = json.loads(attach_task_memory('{"context_summary":"历史已压缩"}'))
        assert prompt['task_memory']['task_brief']['constraints'] == ['不虚构指标']
    finally:
        task_memory_context.reset(token)
    with pytest.raises(ValueError):
        TaskBrief(goal='test', allowed_tools=['shell'])
    with pytest.raises(ValueError):
        TaskBrief(goal='test', constraints=['x' * 251])


@pytest.mark.asyncio
async def test_trace_uses_committed_receipts_and_preserves_owner_isolation(db, monkeypatch):
    _, owner, other, _ = await seed(db)
    monkeypatch.setattr(credits, 'AsyncSessionLocal', db)
    root = 'run:' + str(uuid.uuid4())
    with billing_scope(owner, 'fixture', execution_id=root):
        async with trace_span(owner, root, 'fixture-node'):
            charge = await ModelCharge.begin('fixture-model', [{'role': 'user', 'content': 'private-input-never-in-trace'}], 100)
            charge.record(usage={'prompt_tokens': 10, 'completion_tokens': 20}, output='answer')
            await charge.settle()
            await charge.settle()
    async with db() as s:
        result = await trace_view(s, owner, root)
        assert result['charge_count'] == 1 and result['credits_used'] == .03
        assert len(result['spans']) == 2
        model = next(row for row in result['spans'] if row['kind'] == 'model')
        parent = next(row for row in result['spans'] if row['kind'] == 'stage')
        assert model['parent_id'] == parent['id'] and model['input_tokens'] == 10
        assert 'private-input-never-in-trace' not in json.dumps(result)
        assert not (await trace_view(s, other, root))['spans']


@pytest.mark.asyncio
async def test_cancelled_stage_is_not_recorded_as_completed(db):
    _, owner, _, _ = await seed(db)
    entered = asyncio.Event()
    async def running():
        async with trace_span(owner, 'run:' + str(owner), 'fixture'):
            entered.set()
            await asyncio.Event().wait()
    task = asyncio.create_task(running())
    await entered.wait()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    async with db() as s:
        span = await s.scalar(select(ExecutionSpan))
        assert span.status == 'cancelled' and span.ended_at is not None


@pytest.mark.asyncio
async def test_invalid_delivery_is_not_published_or_silently_retried(db, monkeypatch):
    from app.core.models import AgentRun
    store, owner, _, _ = await seed(db)
    parent, identifier = uuid.uuid4(), uuid.uuid4()
    async with db() as s:
        s.add(AgentRun(id=parent, owner_id=owner, task_type='match', status='completed',
                       input_data={}, result_data={'total_score': 82}))
        await s.commit()
    calls = []
    async def malformed(state):
        calls.append(1)
        return {'result': {'job_title': '开发实习生', 'questions': []}}
    monkeypatch.setattr(workflow, 'interview_agent', malformed)
    await store.enqueue(owner, identifier, 'interview', {'match_run_id': str(parent), 'question_count': 3})
    claim = await store.claim_next()
    await TaskRuntime(claim, store).execute()
    result = await store.load(owner, identifier)
    assert result['status'] == 'failed' and result['failure_code'] == 'invalid_output'
    assert len(calls) == 1
    with pytest.raises(HTTPException):
        await store.retry(owner, identifier)
    async with db() as s:
        run = await s.get(AgentRun, claim['run_id'])
        assert not run.result_data
