"""Actual chat preparation + ASGI ownership, simulated providers, isolated DB."""
import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from app.api import chat_api
from app.core.config import settings
from app.core.database import get_db
from app.core.models import AuthSession, Conversation, Message, User
from app.security.auth import token_hash
from app.services.chat_intent import IntentAnalysis
from app.services.conversation_service import conversation_service


@pytest.mark.asyncio
async def test_goal_survives_real_compaction_clear_and_versioned_retry(db, monkeypatch):
    owner, other = uuid.uuid4(), uuid.uuid4()
    token, other_token = uuid.uuid4().hex, uuid.uuid4().hex
    async with db() as s:
        s.add_all([User(id=x, username=x.hex[:20], password_hash=uuid.uuid4().hex) for x in (owner, other)])
        await s.flush()
        s.add_all([AuthSession(user_id=x, token_hash=token_hash(t), expires_at=datetime.now(UTC)+timedelta(minutes=5))
                   for x, t in ((owner, token), (other, other_token))])
        await s.commit()
    monkeypatch.setattr(chat_api, 'AsyncSessionLocal', db)
    monkeypatch.setattr(settings, 'CHAT_PREFETCH_ENABLED', False)
    monkeypatch.setattr(settings, 'CHAT_SUMMARY_TRIGGER_MESSAGES', 4)
    monkeypatch.setattr(settings, 'CHAT_SUMMARY_KEEP_MESSAGES', 2)
    monkeypatch.setattr(chat_api, 'match_skill', lambda *_: None)
    monkeypatch.setattr(chat_api, 'get_chat_agent_tools', lambda **_: [])
    async def classify(*_, **__):
        return IntentAnalysis(primary_intent='resume', intents=['resume'], risk_flags=[],
                              confidence='high', source='rules', action='allow')
    monkeypatch.setattr(chat_api, 'analyze_intent', classify)
    prompts, summaries = [], []
    async def reply(**kwargs):
        if kwargs['messages'][0]['content'] == chat_api.SUMMARY_SYSTEM_PROMPT:
            summaries.append(kwargs)
            return '历史背景已经压缩，故意省略目标与约束。'
        prompts.append(json.dumps(kwargs['messages'], ensure_ascii=False))
        return '请说明一次真实项目中的技术取舍。'
    monkeypatch.setattr(chat_api.bailian_service, 'chat', reply)
    async def database():
        async with db() as s:
            yield s
    app = FastAPI()
    app.include_router(chat_api.router, prefix='/api')
    app.dependency_overrides[get_db] = database
    brief = {'goal': '准备杭州智能体实习', 'constraints': ['绝不补写个人指标'], 'success_criteria': ['解释三项技术取舍']}
    async with asyncio_timeout(), httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
            base_url='http://test', headers={'Authorization': 'Bearer '+token}) as client:
        first = await client.post('/api/chat/completions', json={'message': '准备面试', 'stream': False, 'task_brief': brief})
        assert first.status_code == 200, first.text
        conversation_id = first.json()['conversation_id']
        async with db() as s:
            for i in range(6):
                await conversation_service.add_message(session=s, owner_id=owner, conversation_id=uuid.UUID(conversation_id),
                    role='user' if i % 2 == 0 else 'assistant', content=f'需要压缩的历史记录{i}')
        response = await client.post('/api/chat/completions', json={'message': '继续准备', 'stream': False,
                                                                  'conversation_id': conversation_id})
        assert response.status_code == 200, response.text
        assert summaries and all(value in prompts[-1] for value in ('绝不补写个人指标', '解释三项技术取舍'))
        assert (await client.get(f'/api/chat/conversations/{conversation_id}/task-brief')).json()['brief'] == brief
        async with db() as s:
            conversation = await s.get(Conversation, uuid.UUID(conversation_id))
            assert conversation.context_summary and conversation.task_brief['version'] == 1
        client.headers['Authorization'] = 'Bearer '+other_token
        assert (await client.get(f'/api/chat/conversations/{conversation_id}/task-brief')).status_code == 404
        client.headers['Authorization'] = 'Bearer '+token
        response = await client.post('/api/chat/completions', json={'message': '开始新目标', 'stream': False,
            'conversation_id': conversation_id, 'clear_task_brief': True})
        assert response.status_code == 200, response.text
        assert '当前用户明确维护的任务目标数据' not in prompts[-1]
        async with db() as s:
            rows = (await s.scalars(select(Message).where(Message.conversation_id == uuid.UUID(conversation_id))
                                   .order_by(Message.created_at, Message.id))).all()
            current = next(row for row in reversed(rows) if row.role == 'user')
            answer = next(row for row in reversed(rows) if row.role == 'assistant')
            assert current.meta_data['execution_manifest']['fingerprint']
            answer.meta_data = {**answer.meta_data, 'incomplete': True}
            current_id = str(current.id)
            await s.commit()
        monkeypatch.setattr(settings, 'BAILIAN_CHAT_MODEL', 'new-fixture-model')
        history = (await client.get(f'/api/chat/conversations/{conversation_id}/messages')).json()
        assert history[-1]['configuration_changed']
        retry = {'message': '开始新目标', 'stream': False, 'conversation_id': conversation_id, 'retry_message_id': current_id}
        assert (await client.post('/api/chat/completions', json=retry)).status_code == 409
        retry['accept_configuration_change'] = True
        adopted = await client.post('/api/chat/completions', json=retry)
        assert adopted.status_code == 200, adopted.text

        from app.core.task_contracts import TaskBrief

        async def suggest_chat(**_):
            return TaskBrief(
                goal='一周内准备杭州智能体实习面试',
                constraints=['不虚构项目数据'],
                success_criteria=['整理3个技术取舍问题'],
            )

        monkeypatch.setattr(chat_api.bailian_service, 'structured_chat', suggest_chat)
        suggested = await client.post(f'/api/chat/conversations/{conversation_id}/task-brief/suggest')
        assert suggested.status_code == 200, suggested.text
        assert suggested.json()['goal'] == '一周内准备杭州智能体实习面试'
        client.headers['Authorization'] = 'Bearer ' + other_token
        assert (await client.post(f'/api/chat/conversations/{conversation_id}/task-brief/suggest')).status_code == 404


def asyncio_timeout():
    import asyncio
    return asyncio.timeout(20)
