import json
import uuid

import pytest
from sqlalchemy import select

from app.api import chat_api
from app.core.config import settings
from app.core.models import Document, Message, User
from app.services import chat_delivery, tool_store
from app.services.knowledge_service import knowledge_service


@pytest.mark.asyncio
@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('research', [False, True])
async def test_fitted_sources_use_one_plain_model_call(db, monkeypatch, stream, research):
    owner = uuid.uuid4()
    user = User(id=owner, username=owner.hex[:20], password_hash=uuid.uuid4().hex)
    documents = [uuid.uuid4(), uuid.uuid4()]
    async with db() as session:
        session.add(user)
        await session.flush()
        session.add_all([Document(id=doc_id, owner_id=owner, filename=f'{index}.md', document_type='knowledge',
                                  minio_object_key=str(doc_id), status='completed')
                         for index, doc_id in enumerate(documents)])
        await session.commit()

    question = '那我想找agent方面实习如何具体安排'
    paragraphs = [
        '准备 Agent 开发实习时，先写一个可以独立运行的数据处理工具，再加模型调用、异常处理、日志和简单测试。'
        '第二阶段围绕一个完整场景加入工具调用和知识库检索，记录验证方法和真实遇到的问题。',
        '投递 Agent 实习前，准备一段项目说明，写清你负责的范围、关键技术取舍、如何测量效果和如何处理失败。'
        '把测试数据和可复现的运行方法写入说明，面试时结合真实经历解释。',
    ]
    searches, model_calls = [], []

    async def search(**args):
        assert args['owner_id'] == owner
        searches.append(args['query'])
        return [{'document_id': str(doc_id), 'content': paragraph, 'score': .6,
                 'source': 'hybrid_reranked', 'chunk_metadata': {}}
                for doc_id, paragraph in zip(documents, paragraphs, strict=True)]

    async def answer(**args):
        model_calls.append(args)
        return '先练基础，再做项目并准备投递。[1][2]'

    async def stream_answer(**args):
        yield await answer(**args)
        args['on_finish']('stop')

    def unexpected_agent(**_):
        raise AssertionError('Fitted evidence already covered the question')

    async def research_with_two_sources(coordinator, on_update=None):
        assert coordinator.include_local is False
        assert coordinator.prefetch_status['references'] == 2
        plan = {'status': 'completed', 'gaps': [], 'evidence': [
            {'url': url, 'title': '本轮公开资料', 'excerpt': paragraph,
             'fetched_at': '2026-11-26', 'fetched_content_sha256': 'fixture'}
            for url, paragraph in zip(('https://www.python.org/doc/', 'https://developer.mozilla.org/en-US/'),
                                      paragraphs, strict=True)]}
        if on_update:
            await on_update(plan)
        return plan

    monkeypatch.setattr(chat_api, 'AsyncSessionLocal', db)
    monkeypatch.setattr(tool_store, 'AsyncSessionLocal', db)
    monkeypatch.setattr(settings, 'CHAT_PREFETCH_ENABLED', True)
    monkeypatch.setattr(settings, 'BAILIAN_CHAT_MODEL', 'glm-5.3')
    monkeypatch.setattr(knowledge_service, 'search', search)
    monkeypatch.setattr(chat_api.bailian_service, 'chat', answer)
    monkeypatch.setattr(chat_api.bailian_service, 'stream_messages', stream_answer)
    monkeypatch.setattr(chat_api, 'get_chat_mcp_agent', unexpected_agent)
    monkeypatch.setattr(chat_delivery, 'get_chat_mcp_agent', unexpected_agent)
    if research:
        monkeypatch.setattr(chat_api, 'wants_research', lambda *_a, **_k: True)
        monkeypatch.setattr(chat_api.ResearchCoordinator, 'run', research_with_two_sources)
    async with db() as session:
        response = await chat_api._prepare_chat_response(chat_api.ChatRequest(
                                                         message=question, stream=stream, web_search=research),
                                                         user, session)
        if stream:
            chunks = [chunk async for chunk in response.body_iterator]
            assert 'data: [DONE]\n\n' in chunks
        else:
            assert response['content'] == '先练基础，再做项目并准备投递。[1][2]'

    assert searches == [question]
    assert len(model_calls) == 1 and model_calls[0]['reasoning_effort'] == 'low'
    prompt = model_calls[0]['messages']
    tools_data = prompt[0]['content'].rsplit('【本轮可用工具名称】', 1)[-1]
    assert json.loads(tools_data)['available_tools'] == []
    context = json.loads(prompt[-1]['content'])
    if research:
        assert len(context['research_evidence']) == 2
        context = json.loads(context['user_context'])
    assert len(context['references']) == 2
    async with db() as session:
        answer_row = await session.scalar(select(Message).where(Message.role == 'assistant'))
        assert answer_row.meta_data['knowledge_prefetch']['sufficient'] is not research
        assert len(answer_row.meta_data['tool_execution']) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('stream', [False, True])
async def test_evidence_skill_without_material_replies_before_model(db, monkeypatch, stream):
    user = User(id=uuid.uuid4(), username=uuid.uuid4().hex[:20], password_hash=uuid.uuid4().hex)
    async with db() as session:
        session.add(user)
        await session.commit()

    def unexpected_model(**_):
        raise AssertionError('A personal evidence skill has nothing to audit')

    monkeypatch.setattr(chat_api, 'AsyncSessionLocal', db)
    monkeypatch.setattr(tool_store, 'AsyncSessionLocal', db)
    monkeypatch.setattr(chat_api.bailian_service, 'chat', unexpected_model)
    monkeypatch.setattr(chat_delivery.bailian_service, 'stream_messages', unexpected_model)
    async with db() as session:
        response = await chat_api._prepare_chat_response(chat_api.ChatRequest(
            message='帮我检查简历经历里的证据。', skill_id='resume-evidence-check', stream=stream), user, session)
        if stream:
            chunks = [chunk async for chunk in response.body_iterator]
            assert 'data: [DONE]\n\n' in chunks
        else:
            assert response['skill_acceptance']['status'] == 'needs_input'
    async with db() as session:
        answer = await session.scalar(select(Message).where(Message.role == 'assistant'))
        assert '请先提供' in answer.content
        assert answer.meta_data['skill_acceptance']['semantic_audits'] == 0
