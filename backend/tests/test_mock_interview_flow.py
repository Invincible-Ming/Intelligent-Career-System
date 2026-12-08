"""Interview streaming/deletion against disposable schemas; no real model calls."""
import asyncio
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from sqlalchemy import select, update

from app.api import mock_interview_api as api
from app.core.database import get_db
from app.core.models import AuthSession, MockInterviewSession, OperationLease, User
from app.security.auth import token_hash
from app.services.credits import credit_actor

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_TTS_DB_TESTS') != '1', reason='Requires explicit isolated PostgreSQL test opt-in')]


@pytest_asyncio.fixture
async def practice(db, monkeypatch):
    owner, identifier = uuid.uuid4(), uuid.uuid4()
    async with db() as session:
        await session.execute(User.__table__.insert().values(
            id=owner, username='review_' + owner.hex[:20], password_hash=uuid.uuid4().hex, is_admin=False, is_active=True))
        session.add(MockInterviewSession(id=identifier, owner_id=owner, title='公司 · 岗位',
            questions=[{'question': '请介绍你的项目', 'answer_points': ['说明设计取舍']}], turns=[], status='active', version=0))
        await session.commit()
    monkeypatch.setattr(api, 'AsyncSessionLocal', db)
    return SimpleNamespace(owner=SimpleNamespace(id=owner), identifier=identifier, db=db,
        body=api.PracticeAnswer(request_id=uuid.uuid4(), version=0, answer='我负责了检索设计'))


async def test_feedback_arrives_before_model_finishes_and_retry_is_idempotent(practice, monkeypatch):
    release = asyncio.Event()
    result = {'comment': '你抓住了重点。', 'strengths': ['回答具体'], 'improvements': ['补充指标'],
              'example_answer': '如果由我设计，会先测量延迟。', 'accuracy': 80, 'clarity': 80, 'structure': 80}
    raw = json.dumps(result, ensure_ascii=False)
    boundary = raw.index('。') + 1
    calls = []

    async def stream(**kwargs):
        calls.append(kwargs)
        assert kwargs['json_mode'] is True
        yield raw[:boundary]
        await release.wait()
        yield raw[boundary:]
        kwargs['on_finish']('stop')

    monkeypatch.setattr(api.bailian_service, 'stream_messages', stream)
    async with practice.db() as db:
        events = api._answer_events(practice.identifier, practice.body, practice.owner, db, stream_feedback=True)
        assert (await anext(events))['type'] == 'started'
        first = await asyncio.wait_for(anext(events), 2)
        assert first['type'] == 'feedback' and '你抓住了重点' in first['text']
        async with practice.db() as other:
            row = await other.get(MockInterviewSession, practice.identifier)
            assert row.version == 0 and row.turns == [] and row.lease_token is not None
        release.set()
        tail = [event async for event in events]
        assert tail[-1]['practice']['status'] == 'completed'
        assert tail[-1]['practice']['turns'][0]['feedback']['score'] == 80
    async with practice.db() as db:
        replay = await api.answer_practice(practice.identifier, practice.body, practice.owner, db)
        assert replay['version'] == 1 and len(calls) == 1


async def test_retry_uses_selected_question_and_persists_grounded_comparison(practice, monkeypatch):
    original_id = practice.identifier
    chosen = {'question': '为什么选择混合检索？', 'answer_points': ['说明关键词召回', '解释融合的收益']}
    previous_answer = '我用关键词找到岗位术语。'
    next_answer = '关键词匹配岗位术语，向量检索找近义表达，融合两路提升覆盖。'
    async with practice.db() as db:
        source = await db.get(MockInterviewSession, original_id)
        source.questions = [*source.questions, chosen, {'question': '未作答', 'answer_points': ['举例']}]
        source.turns = [{'answer': '第一题回答'}, {'answer': previous_answer}]
        source.status = 'ended'
        source.finished_at = datetime.now(UTC)
        await db.commit()

    calls = []

    async def stream(**kwargs):
        calls.append(kwargs)
        payload = kwargs['messages'][-1]['content']
        for text in (chosen['question'], previous_answer, next_answer, *chosen['answer_points']):
            assert text in payload
        yield json.dumps({
            'comment': '本次说明了融合的收益。', 'strengths': ['有具体做法'], 'improvements': ['可补实验数据'],
            'example_answer': '融合两路结果后再做对照。', 'accuracy': 85, 'clarity': 80, 'structure': 80,
            'point_checks': [
                {'point_number': 1, 'before': {'status': 'covered', 'quote': '我用关键词找到岗位术语'},
                 'after': {'status': 'covered', 'quote': '编造的摘录'}},
                {'point_number': 2, 'before': {'status': 'missing'},
                 'after': {'status': 'covered', 'quote': '融合两路提升覆盖'}},
            ],
        }, ensure_ascii=False)
        kwargs['on_finish']('stop')

    monkeypatch.setattr(api.bailian_service, 'stream_messages', stream)
    body = api.StartQuestionRetry(request_id=uuid.uuid4(), question_number=2)
    async with practice.db() as db:
        created = await api.retry_question(original_id, body, practice.owner, db)
        assert created['retry'] == {'session_id': str(original_id), 'question_number': 2}
        assert created['question']['text'] == chosen['question'] and created['question_count'] == 1
        assert 'retry_comparison' not in created
        assert await api.retry_question(original_id, body, practice.owner, db) == created
        with pytest.raises(HTTPException) as mismatch:
            await api.retry_question(original_id, body.model_copy(update={'question_number': 1}), practice.owner, db)
        assert mismatch.value.status_code == 409
        with pytest.raises(HTTPException) as unanswered:
            await api.retry_question(original_id, body.model_copy(update={'question_number': 3}), practice.owner, db)
        assert unanswered.value.status_code == 422
        with pytest.raises(HTTPException) as forbidden:
            await api.retry_question(original_id, body, SimpleNamespace(id=uuid.uuid4()), db)
        assert forbidden.value.status_code == 404

    submission = api.PracticeAnswer(request_id=uuid.uuid4(), version=0, answer=next_answer)
    async with practice.db() as db:
        events = api._answer_events(body.request_id, submission, practice.owner, db, stream_feedback=True)
        finished = [event async for event in events][-1]['practice']
        assert finished['status'] == 'completed'
        comparison = finished['retry_comparison']
        assert comparison['before_answer'] == previous_answer and comparison['after_answer'] == next_answer
        assert comparison['points'][0]['after'] == {'status': 'unverified', 'quote': ''}
        assert comparison['points'][1] == {
            'point': chosen['answer_points'][1],
            'before': {'status': 'missing', 'quote': ''},
            'after': {'status': 'covered', 'quote': '融合两路提升覆盖'},
        }
    async with practice.db() as db:
        assert await api.answer_practice(body.request_id, submission, practice.owner, db) == finished
        assert len(calls) == 1
        source = await db.get(MockInterviewSession, original_id)
        assert source.turns == [{'answer': '第一题回答'}, {'answer': previous_answer}]


async def test_invalid_stream_does_not_save_partial_scores(practice, monkeypatch):
    async def broken(**kwargs):
        yield '{"comment":"不完整的反馈"'
        kwargs['on_finish']('length')

    monkeypatch.setattr(api.bailian_service, 'stream_messages', broken)
    async with practice.db() as db:
        events = api._answer_events(practice.identifier, practice.body, practice.owner, db, stream_feedback=True)
        assert (await anext(events))['type'] == 'started'
        with pytest.raises(HTTPException) as failure:
            async for _ in events:
                pass
        assert failure.value.status_code == 502
    async with practice.db() as db:
        row = await db.get(MockInterviewSession, practice.identifier)
        assert row.turns == [] and row.version == 0 and row.lease_token is None


async def test_disconnect_after_claim_releases_execution_lease(practice):
    async with practice.db() as db:
        response = await api.stream_answer_practice(practice.identifier, practice.body, practice.owner, db)
        assert response.media_type == 'text/event-stream'
        # Closing a started stream must close its underlying claimed generator.
        assert 'started' in await anext(response.body_iterator)
        await response.body_iterator.aclose()
    async with practice.db() as db:
        row = await db.get(MockInterviewSession, practice.identifier)
        assert row.lease_token is None and row.version == 0


async def test_disconnect_during_preview_closes_model_stream(practice, monkeypatch):
    closed = asyncio.Event()

    async def stream(**kwargs):
        try:
            yield '{"comment":"正在分析你的回答'
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(api.bailian_service, 'stream_messages', stream)
    async with practice.db() as db:
        events = api._answer_events(practice.identifier, practice.body, practice.owner, db, stream_feedback=True)
        assert (await anext(events))['type'] == 'started'
        assert (await anext(events))['type'] == 'feedback'
        await events.aclose()
        assert closed.is_set()
    async with practice.db() as db:
        row = await db.get(MockInterviewSession, practice.identifier)
        assert row.lease_token is None and row.version == 0


async def test_delete_checks_owner_and_refuses_inflight_feedback(practice):
    async with practice.db() as db:
        with pytest.raises(HTTPException) as failure:
            await api.delete_practice(practice.identifier, SimpleNamespace(id=uuid.uuid4()), db)
        assert failure.value.status_code == 404
    async with practice.db() as db:
        await db.execute(update(MockInterviewSession).where(MockInterviewSession.id == practice.identifier).values(
            lease_token=uuid.uuid4(), lease_until=datetime.now(UTC) + timedelta(seconds=30)))
        await db.commit()
        with pytest.raises(HTTPException) as failure:
            await api.delete_practice(practice.identifier, practice.owner, db)
        assert failure.value.status_code == 409
        await db.execute(update(MockInterviewSession).where(MockInterviewSession.id == practice.identifier).values(
            lease_until=datetime.now(UTC) - timedelta(seconds=1)))
        await db.commit()
        response = await api.delete_practice(practice.identifier, practice.owner, db)
        assert response.status_code == 204
    async with practice.db() as db:
        assert await db.scalar(select(MockInterviewSession.id).where(MockInterviewSession.id == practice.identifier)) is None


async def test_http_stream_keeps_authenticated_billing_scope_until_result(practice, monkeypatch):
    token = uuid.uuid4().hex + uuid.uuid4().hex
    async with practice.db() as db:
        db.add(AuthSession(token_hash=token_hash(token), user_id=practice.owner.id,
                           expires_at=datetime.now(UTC) + timedelta(minutes=5)))
        await db.commit()

    async def database():
        async with practice.db() as db:
            yield db

    async def stream(**kwargs):
        assert credit_actor.get().owner_id == practice.owner.id
        async with practice.db() as db:
            lease = await db.scalar(select(OperationLease.id).where(OperationLease.owner_id == practice.owner.id))
            assert lease is not None
        yield json.dumps({'comment': '需要展开细节', 'strengths': ['简洁'], 'improvements': ['举例'],
                          'example_answer': '我会先分析需求。', 'accuracy': 60, 'clarity': 70, 'structure': 60}, ensure_ascii=False)
        kwargs['on_finish']('stop')

    monkeypatch.setattr(api.bailian_service, 'stream_messages', stream)
    app = FastAPI()
    app.include_router(api.router, prefix='/api')
    app.dependency_overrides[get_db] = database
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        response = await client.post(f'/api/interview-sessions/{practice.identifier}/answers/stream',
            headers={'Authorization': 'Bearer ' + token}, json=practice.body.model_dump(mode='json'))
        assert response.status_code == 200, response.text
        assert '"type": "result"' in response.text
        assert '"type": "error"' not in response.text
    async with practice.db() as db:
        assert await db.scalar(select(OperationLease.id).where(OperationLease.owner_id == practice.owner.id)) is None
