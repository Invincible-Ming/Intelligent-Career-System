"""Real parent/child recovery and acceptance. No paid provider calls."""
import asyncio
import uuid
from collections import Counter

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from test_task_worker import nodes, seed

from app.agents import workflow
from app.api.preparation_api import PreparationRequest
from app.core.models import CareerPreparation, MobileJob
from app.services.preparations import PreparationStore
from app.services.task_runtime import TaskRuntime
from app.services.task_store import TaskStore


def plan_payload(match):
    return {'match': match, 'outputs': ['interview', 'learning'], 'difficulty': 'intermediate',
            'question_count': 3, 'available_weeks': 4, 'hours_per_week': 10}


async def advance(db, store, identifier):
    async with db() as s:
        row = await s.get(CareerPreparation, identifier)
        row.next_check_at = func.clock_timestamp()
        await s.commit()
    await store.advance_once()
    return await store.read((await owner_of(db, identifier)), identifier)


async def owner_of(db, identifier):
    async with db() as s:
        return (await s.get(CareerPreparation, identifier)).owner_id


def plan_nodes(monkeypatch):
    count = Counter()
    async def interview(state):
        count['interview'] += 1
        return {'result': {'job_title': '开发实习生', 'questions': [
            {'question': f'项目第{i}个设计取舍是什么', 'question_type': '项目', 'purpose': '验证设计',
             'answer_points': ['说明目标约束', '说明实现选择', '说明测量方法']} for i in range(3)]}}
    async def learning(state):
        count['learning'] += 1
        return {'result': {'target_role': '开发实习生', 'summary': '按差距练习', 'items': [
            {'skill': '恢复机制', 'priority': 'high', 'reason': '岗位要求', 'estimated_days': 3,
             'tasks': ['编写故障恢复测试']}], 'weekly_plan': ['第一周完成故障恢复练习']}}
    monkeypatch.setattr(workflow, 'interview_agent', interview)
    monkeypatch.setattr(workflow, 'learning_agent', learning)
    return count


@pytest.mark.asyncio
async def test_sequential_plan_survives_repeated_advances_and_requires_final_user_acceptance(db, monkeypatch):
    child, owner, other, match = await seed(db)
    counts = nodes(monkeypatch)
    generated = plan_nodes(monkeypatch)
    store, identifier = PreparationStore(db), uuid.uuid4()
    first = await store.create(owner, identifier, plan_payload(match))
    assert first == await store.create(owner, identifier, plan_payload(match))
    with pytest.raises(HTTPException):
        await store.read(other, identifier)
    for stage in ('match', 'interview', 'learning'):
        claim = None
        for _ in range(5):
            await advance(db, store, identifier)
            claim = await child.claim_next()
            if claim:
                break
        assert claim is not None, await store.read(owner, identifier)
        assert claim['kind'] == stage
        await TaskRuntime(claim, child).execute()
        row = await advance(db, store, identifier)
        step = next(s for s in row['stages'] if s['kind'] == stage)
        assert step['status'] == 'completed', await child.load(owner, claim['identifier'])
    row = await store.read(owner, identifier)
    assert row['status'] == 'needs_input' and row['awaiting_acceptance']
    with pytest.raises(HTTPException):
        await store.continue_plan(owner, identifier, request_id=uuid.uuid4())
    done = await store.continue_plan(owner, identifier, request_id=uuid.uuid4(), confirm_completion=True)
    assert done['status'] == 'completed' and done['completion_receipt']['source'] == 'user'
    assert counts == {'resume': 1, 'jd': 1, 'match': 1, 'verify': 1} and generated == {'interview': 1, 'learning': 1}
    async with db() as s:
        assert await s.scalar(select(func.count()).select_from(MobileJob)) == 3


@pytest.mark.asyncio
async def test_coordinator_crash_after_child_commit_rejoins_instead_of_resubmitting(db, monkeypatch):
    _, owner, _, match = await seed(db)
    store, identifier = PreparationStore(db), uuid.uuid4()
    await store.create(owner, identifier, plan_payload(match))
    original = TaskStore.enqueue
    failed = False
    async def enqueue(self, *args, **kwargs):
        nonlocal failed
        result = await original(self, *args, **kwargs)
        if not failed:
            failed = True
            raise RuntimeError('fixture-crash-after-commit')
        return result
    monkeypatch.setattr(TaskStore, 'enqueue', enqueue)
    with pytest.raises(RuntimeError):
        await store.advance_once()
    await advance(db, store, identifier)
    async with db() as s:
        assert await s.scalar(select(func.count()).select_from(MobileJob)) == 1
    assert (await store.read(owner, identifier))['stages'][0]['run_id']


@pytest.mark.asyncio
async def test_parallel_coordinators_cancel_and_capacity_boundaries(db):
    child, owner, other, match = await seed(db)
    store, identifier = PreparationStore(db), uuid.uuid4()
    await store.create(owner, identifier, plan_payload(match))
    await asyncio.gather(*(store.advance_once() for _ in range(6)))
    async with db() as s:
        assert await s.scalar(select(func.count()).select_from(MobileJob)) == 1
    with pytest.raises(HTTPException):
        await store.cancel(other, identifier)
    result = await store.cancel(owner, identifier)
    assert result['status'] == 'cancelled'
    assert (await child.load(owner, uuid.UUID(result['stages'][0]['job_id'])))['status'] == 'cancelled'
    assert await store.advance_once() is False
    for _ in range(4):
        await store.create(owner, uuid.uuid4(), plan_payload(match))
    with pytest.raises(HTTPException) as error:
        await store.create(owner, uuid.uuid4(), plan_payload(match))
    assert error.value.status_code == 429


def test_plan_cannot_expand_into_arbitrary_actions():
    with pytest.raises(ValueError):
        PreparationRequest(request_id=uuid.uuid4(), match={'resume_document_id': uuid.uuid4(), 'jd_text': '岗位'}, outputs=['shell'])


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel', [False, True])
async def test_resume_commit_then_parent_crash_rejoins_latest_child(db, monkeypatch, cancel):
    children, owner, _, match = await seed(db)
    nodes(monkeypatch, valid=False)
    store, identifier = PreparationStore(db), uuid.uuid4()
    await store.create(owner, identifier, plan_payload(match))
    await advance(db, store, identifier)
    await TaskRuntime(await children.claim_next(), children).execute()
    paused = await advance(db, store, identifier)
    old_job = paused['stages'][0]['job_id']
    original = TaskStore.enqueue
    async def crash(self, *args, **kwargs):
        await original(self, *args, **kwargs)
        raise RuntimeError('fixture-crash-after-resume-commit')
    monkeypatch.setattr(TaskStore, 'enqueue', crash)
    with pytest.raises(RuntimeError):
        await store.continue_plan(owner, identifier, request_id=uuid.uuid4(), feedback='补充实际技术取舍')
    monkeypatch.setattr(TaskStore, 'enqueue', original)
    assert (await store.read(owner, identifier))['stages'][0]['job_id'] == old_job
    if cancel:
        row = await store.cancel(owner, identifier)
    else:
        row = await advance(db, store, identifier)
    assert row['stages'][0]['job_id'] != old_job
    current = await children.load(owner, uuid.UUID(row['stages'][0]['job_id']))
    assert current['status'] == ('cancelled' if cancel else 'queued')
    assert row['status'] == ('cancelled' if cancel else 'running')
    async with db() as s:
        assert await s.scalar(select(func.count()).select_from(MobileJob)) == 2


@pytest.mark.asyncio
async def test_continue_receipt_replay_does_not_apply_old_feedback_to_a_later_stage(db, monkeypatch):
    child, owner, _, match = await seed(db)
    nodes(monkeypatch, valid=False)
    store, identifier, request = PreparationStore(db), uuid.uuid4(), uuid.uuid4()
    await store.create(owner, identifier, plan_payload(match))
    await advance(db, store, identifier)
    await TaskRuntime(await child.claim_next(), child).execute()
    await advance(db, store, identifier)
    first = await store.continue_plan(owner, identifier, request_id=request, feedback='补充事实')
    # Mark the parent as waiting at another stage to emulate a delayed HTTP retry.
    async with db() as s:
        row = await s.get(CareerPreparation, identifier)
        steps = [dict(step) for step in row.stages]
        steps[0]['status'] = 'completed'
        row.stages, row.status, row.message = steps, 'needs_input', '下一个阶段等待处理'
        await s.commit()
    again = await store.continue_plan(owner, identifier, request_id=request, feedback='补充事实')
    assert again['status'] == 'needs_input' and again['message'] == '下一个阶段等待处理'
    with pytest.raises(HTTPException) as error:
        await store.continue_plan(owner, identifier, request_id=request, feedback='替换旧反馈')
    assert error.value.status_code == 409
    assert first['stages'][0]['job_id'] == again['stages'][0]['job_id']


@pytest.mark.asyncio
async def test_bounded_batch_advances_multiple_plans_in_one_poll(db):
    _, owner, _, match = await seed(db)
    store = PreparationStore(db)
    for _ in range(4):
        await store.create(owner, uuid.uuid4(), plan_payload(match))
    assert await store.advance_batch(limit=3) == 3
    async with db() as s:
        assert await s.scalar(select(func.count()).select_from(MobileJob)) == 3


@pytest.mark.asyncio
async def test_stale_stage_and_premature_completion_never_submit_another_operation(db, monkeypatch):
    children, owner, _, match = await seed(db)
    nodes(monkeypatch, valid=False)
    store, identifier = PreparationStore(db), uuid.uuid4()
    await store.create(owner, identifier, plan_payload(match))
    await advance(db, store, identifier)
    await TaskRuntime(await children.claim_next(), children).execute()
    await advance(db, store, identifier)
    for inputs in ({'confirm_completion': True}, {'expected_job_id': uuid.uuid4()}):
        with pytest.raises(HTTPException) as error:
            await store.continue_plan(owner, identifier, request_id=uuid.uuid4(), **inputs)
        assert error.value.status_code == 409
    async with db() as s:
        assert await s.scalar(select(func.count()).select_from(MobileJob)) == 1
