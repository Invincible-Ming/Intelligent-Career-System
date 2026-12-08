"""Real PostgreSQL + ASGI integration, isolated schema, all model calls mocked."""
import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from app.api import chat_api
from app.api.executions_api import router as executions_router
from app.core.config import settings
from app.core.database import get_db
from app.core.models import AuthSession, ChatGenerationLease, Message, User
from app.security.auth import token_hash
from app.services.chat_intent import IntentAnalysis
from app.skills import acceptance
from app.skills.acceptance import Audit

FACT = '我负责异步任务队列和失败重试，实现了按用户隔离的文档处理。'
EVIDENCE_DRAFT = '## 总体判断\n目前只有本人陈述。\n## 重点检查\n' + FACT + '\n## 优先补证\n请补充脱敏的实现说明。'
STORY_DRAFT = ('## 已知事实与待补信息\n' + FACT + '\n## STAR 故事\n'
    '**S 背景**：文档处理项目。\n**T 任务**：负责文档队列。\n'
    '**A 行动**：实现失败重试。\n**R 结果**：实现用户隔离。\n'
    '## 口述稿\n' + FACT + '\n## 可能追问\n如何验证隔离？')


@pytest.mark.asyncio
@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('skill_id', ['resume-evidence-check', 'behavioral-interview-stories'])
async def test_receipt_stream_repair_history_execution_and_owner_scope(db, monkeypatch, stream, skill_id):
    token, other_token = uuid.uuid4().hex, uuid.uuid4().hex
    owner, other = uuid.uuid4(), uuid.uuid4()
    async with db() as session:
        session.add_all([User(id=x, username=x.hex[:20], password_hash=uuid.uuid4().hex) for x in (owner, other)])
        await session.flush()
        session.add_all([AuthSession(user_id=x, token_hash=token_hash(t),
            expires_at=datetime.now(UTC) + timedelta(minutes=5)) for x, t in ((owner, token), (other, other_token))])
        await session.commit()
    monkeypatch.setattr(chat_api, 'AsyncSessionLocal', db)
    monkeypatch.setattr(settings, 'CHAT_PREFETCH_ENABLED', False)
    monkeypatch.setattr(settings, 'SKILL_ACCEPTANCE_ENABLED', True)
    monkeypatch.setattr(chat_api, 'get_chat_agent_tools', lambda **_: [])
    async def classify(*_, **__):
        return IntentAnalysis(primary_intent='resume', intents=['resume'], risk_flags=[],
            confidence='high', source='rules', action='allow')
    monkeypatch.setattr(chat_api, 'analyze_intent', classify)
    draft = EVIDENCE_DRAFT if skill_id == 'resume-evidence-check' else STORY_DRAFT
    calls = []
    async def reply(**kwargs):
        is_repair = kwargs.get('max_retries') == 0
        calls.append('repair' if is_repair else 'draft')
        return draft if is_repair else draft + '\n提升90%。'
    async def generate(**kwargs):
        calls.append('draft')
        yield draft + '\n提升90%。'
        kwargs['on_finish']('stop')
    async def audit(**kwargs):
        calls.append('audit')
        material = [s for s in kwargs['user_prompt'].split('message:')]
        assert len(material) > 1  # Current message must survive actual prompt fitting.
        import json
        source_id = json.loads(kwargs['user_prompt'])['sources'][0]['source_id']
        return Audit(material_sufficient=True,
            issues=['invented_metrics'] if calls.count('audit') == 1 else [],
            evidence=[{'claim': FACT, 'source_id': source_id, 'quote': FACT}],
            stories=[{'answer_s': '文档处理项目。', 'answer_t': '负责文档队列。',
                      'answer_a': '实现失败重试。', 'answer_r': '实现用户隔离。'}] if skill_id.endswith('stories') else [])
    monkeypatch.setattr(chat_api.bailian_service, 'chat', reply)
    monkeypatch.setattr(chat_api.bailian_service, 'stream_messages', generate)
    monkeypatch.setattr(acceptance.bailian_service, 'structured_chat', audit)
    async def database():
        async with db() as session:
            yield session
    app = FastAPI()
    app.include_router(chat_api.router, prefix='/api')
    app.include_router(executions_router, prefix='/api')
    app.dependency_overrides[get_db] = database
    async with asyncio.timeout(20), httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
            base_url='http://test', headers={'Authorization': 'Bearer ' + token}) as client:
        response = await client.post('/api/chat/completions', json={
            'message': '请整理我的经历。' + FACT, 'skill_id': skill_id, 'stream': stream})
        assert response.status_code == 200, response.text
        assert calls == ['draft', 'audit', 'repair', 'audit']
        if stream:
            assert '"event": "answer_replace"' in response.text and '[DONE]' in response.text
        async with db() as session:
            answer = await session.scalar(select(Message).where(Message.role == 'assistant'))
            assert answer.content == draft
            receipt = answer.meta_data['skill_acceptance']
            assert receipt['status'] == 'passed' and receipt['corrections'] == 1
            message_id, conversation_id = str(answer.id), str(answer.conversation_id)
            assert await session.scalar(select(ChatGenerationLease.conversation_id)) is None
        history = (await client.get(f'/api/chat/conversations/{conversation_id}/messages')).json()
        assert history[-1]['skill_acceptance'] == receipt
        page = (await client.get('/api/executions?kind=skill')).json()
        assert [x['execution_id'] for x in page['items']] == ['skill:' + message_id]
        detail = (await client.get('/api/executions/skill:' + message_id)).json()
        assert detail['skill_acceptance'] == receipt and detail['answer'] == draft
        assert detail['next_action']['href'] == '/chat/' + conversation_id
        status = (await client.get('/api/executions/skill:' + message_id + '/status')).json()
        assert status['status'] == 'completed' and 'answer' not in status
        client.headers['Authorization'] = 'Bearer ' + other_token
        assert (await client.get('/api/executions/skill:' + message_id + '/status')).status_code == 404
        assert (await client.get('/api/executions/skill:' + message_id)).status_code == 404
        assert (await client.get('/api/executions?kind=skill')).json()['items'] == []


@pytest.mark.asyncio
async def test_stopping_stream_cancels_inflight_audit_and_releases_chat_lease(db, monkeypatch):
    owner = uuid.uuid4()
    async with db() as session:
        user = User(id=owner, username=owner.hex[:20], password_hash=uuid.uuid4().hex)
        session.add(user)
        await session.commit()
    monkeypatch.setattr(chat_api, 'AsyncSessionLocal', db)
    monkeypatch.setattr(settings, 'CHAT_PREFETCH_ENABLED', False)
    monkeypatch.setattr(settings, 'SKILL_ACCEPTANCE_ENABLED', True)
    monkeypatch.setattr(chat_api, 'get_chat_agent_tools', lambda **_: [])
    async def classify(*_, **__):
        return IntentAnalysis(primary_intent='resume', intents=['resume'], risk_flags=[],
            confidence='high', source='rules', action='allow')
    async def generate(**kwargs):
        yield EVIDENCE_DRAFT
        kwargs['on_finish']('stop')
    started, stopped = asyncio.Event(), asyncio.Event()
    async def audit(**kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
    monkeypatch.setattr(chat_api, 'analyze_intent', classify)
    monkeypatch.setattr(chat_api.bailian_service, 'stream_messages', generate)
    monkeypatch.setattr(acceptance.bailian_service, 'structured_chat', audit)
    async with db() as session:
        response = await chat_api._prepare_chat_response(chat_api.ChatRequest(message=FACT,
            skill_id='resume-evidence-check', stream=True), user, session)
        async def consume():
            async for _ in response.body_iterator:
                pass
        task = asyncio.create_task(consume())
        await asyncio.wait_for(started.wait(), timeout=3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert stopped.is_set()
    async with db() as session:
        assert await session.scalar(select(ChatGenerationLease.conversation_id)) is None
        answer = await session.scalar(select(Message).where(Message.role == 'assistant'))
        assert answer.meta_data['incomplete'] is True
        assert (answer.meta_data.get('skill_acceptance') or {}).get('status') != 'passed'
