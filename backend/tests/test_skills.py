"""Skill discovery, scoped tools, owned context and real chat API integration."""
import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from langchain_core.tools import StructuredTool
from sqlalchemy import select

from app.api import chat_api as api
from app.core.config import settings
from app.core.database import get_db
from app.core.models import (
    AgentRun,
    AuthSession,
    ChatGenerationLease,
    Document,
    DocumentParse,
    Message,
    MockInterviewSession,
    User,
)
from app.security.auth import token_hash
from app.services.chat_evidence import ChatEvidence
from app.services.tool_gateway import ToolGateway
from app.skills.context import context_block, interview_context, match_context
from app.skills.registry import catalog, get_skill, instruction_block


def test_catalog_is_discoverable_and_only_selected_instructions_load():
    assert len(catalog()) == 10
    summary = [item.summary() for item in catalog().values()]
    assert all('instructions' not in item for item in summary)
    skill = get_skill('tailor-resume')
    assert skill.instructions in instruction_block(skill)
    assert get_skill('company-research').instructions not in instruction_block(skill)
    assert instruction_block(None) == ''
    for value in ('../../.env', 'not-installed'):
        with pytest.raises(ValueError):
            get_skill(value)


def test_context_cannot_exceed_its_byte_budget_or_mutate_the_original():
    value = {'title': '目标公司', 'turns': [{'number': n, 'question': '问题' * 200,
        'answer': '回答' * 600, 'comment': '点评' * 200, 'improvements': ['改进' * 150]} for n in range(6)]}
    output = context_block(value, max_bytes=1800)
    assert len(output.encode()) <= 1800
    assert len(value['turns']) == 6 and len(value['turns'][0]['answer']) == 1200
    assert context_block(value, max_bytes=10) == ''


@pytest.mark.asyncio
@pytest.mark.parametrize('skill_id', ['interview-retrospective', 'resume-evidence-check', 'behavioral-interview-stories'])
async def test_skill_tool_scope_only_narrows_existing_gateway_permissions(skill_id):
    calls, rejected = [], []

    async def search(query: str):
        calls.append(query)
        return {'results': []}

    async def reject(*args, **kwargs):
        rejected.append(kwargs['error_code'])

    class Store:
        async def ensure(self, _):
            return None

    store = Store()
    store.reject = reject
    gateway = ToolGateway(uuid.uuid4(), web_allowed=True, store=store,
                          allowed_tools=get_skill(skill_id).tools)
    tool = StructuredTool.from_function(coroutine=search, name='search_web', description='search')
    assert gateway.register(tool, provider='http') is None
    result = await gateway.execute('search_web', {'query': '不会发出去'})
    assert result['error']['code'] == 'permission_denied'
    assert calls == [] and rejected == ['permission_denied']
    assert 'arbitrary_shell' not in ToolGateway(uuid.uuid4(), allowed_tools={'arbitrary_shell'}).allowed_tools


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv('RUN_TTS_DB_TESTS') != '1', reason='Isolated PostgreSQL opt-in')
async def test_owned_interview_context_and_chat_skill_lifecycle(db, monkeypatch):
    owner, other, practice_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    match_id = uuid.uuid4()
    token = uuid.uuid4().hex
    feedback = {'score': 65, 'accuracy': 60, 'clarity': 70, 'structure': 65,
                'comment': '缺少具体指标', 'improvements': ['补充延迟测量方法']}
    async with db() as session:
        for who in (owner, other):
            await session.execute(User.__table__.insert().values(id=who, username='skill_' + who.hex[:20],
                password_hash=uuid.uuid4().hex, is_active=True, is_admin=False))
        session.add(AuthSession(user_id=owner, token_hash=token_hash(token),
                               expires_at=datetime.now(UTC) + timedelta(minutes=5)))
        session.add(MockInterviewSession(id=practice_id, owner_id=owner, title='某公司 · Agent实习',
            questions=[{'question': '你怎么评测检索？'}], turns=[{'number': 1, 'question': '你怎么评测检索？',
                'answer': '我记录了检索延迟', 'feedback': feedback}], status='active', version=1))
        session.add(AgentRun(id=match_id, owner_id=owner, task_type='match', status='completed',
            input_data={}, result_data={'job_analysis': {'job_title': '指定的 Agent 岗位'}}))
        await session.commit()
    async with db() as session:
        with pytest.raises(HTTPException) as failure:
            await interview_context(session, other, practice_id)
        assert failure.value.status_code == 404
        context = await interview_context(session, owner)
        assert context['practice_id'] == str(practice_id)
        assert '我记录了检索延迟' in context_block(context)

    monkeypatch.setattr(api, 'AsyncSessionLocal', db)
    monkeypatch.setattr(settings, 'GENERATION_REQUESTS_PER_MINUTE', 100)
    monkeypatch.setattr(settings, 'CHAT_PREFETCH_ENABLED', False)
    monkeypatch.setattr(api, 'get_chat_agent_tools', lambda **_: [])
    prompts = []

    async def reply(**kwargs):
        prompts.append(kwargs['messages'])
        return '本次面试应补充延迟测量方法。'

    async def stream(**kwargs):
        prompts.append(kwargs['messages'])
        yield '先补充延迟测量方法。'
        kwargs['on_finish']('stop')

    monkeypatch.setattr(api.bailian_service, 'chat', reply)
    monkeypatch.setattr(api.bailian_service, 'stream_messages', stream)

    async def database():
        async with db() as session:
            yield session

    app = FastAPI()
    app.include_router(api.router, prefix='/api')
    app.dependency_overrides[get_db] = database
    async with asyncio.timeout(20), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test',
            headers={'Authorization': 'Bearer ' + token}) as client:
        assert (await client.get('/api/chat/skills', headers={'Authorization': ''})).status_code == 401
        assert len((await client.get('/api/chat/skills')).json()) == 10
        body = {'message': '帮我复盘面试回答', 'skill_id': 'interview-retrospective',
                'skill_context_id': str(practice_id), 'stream': False}
        response = await client.post('/api/chat/completions', json=body)
        assert response.status_code == 200, response.text
        value = response.json()
        assert value['skill']['applied'] is True and value['skill']['context_id'] == str(practice_id)
        assert '我记录了检索延迟' in prompts[-1][0]['content']
        assert get_skill('interview-retrospective').instructions in prompts[-1][0]['content']
        assert get_skill('tailor-resume').instructions not in prompts[-1][0]['content']
        history = (await client.get(f"/api/chat/conversations/{value['conversation_id']}/messages")).json()
        assert all(row['skill']['id'] == 'interview-retrospective' for row in history)

        automatic = await client.post('/api/chat/completions', json={
            'message': '帮我复盘最近一次面试回答', 'stream': False})
        assert automatic.status_code == 200, automatic.text
        assert automatic.json()['skill']['selection'] == 'automatic'
        assert automatic.json()['skill']['context_id'] == str(practice_id)
        # A retry with omitted routing metadata restores the persisted skill.
        async with db() as session:
            answer = await session.get(Message, uuid.UUID(automatic.json()['message_id']))
            answer.meta_data = {**answer.meta_data, 'incomplete': True}
            await session.commit()
        user_rows = (await client.get(f"/api/chat/conversations/{automatic.json()['conversation_id']}/messages")).json()
        original_user = next(row for row in user_rows if row['role'] == 'user')
        retried = await client.post('/api/chat/completions', json={
            'conversation_id': automatic.json()['conversation_id'], 'retry_message_id': original_user['id'],
            'message': '帮我复盘最近一次面试回答', 'stream': False})
        assert retried.status_code == 200, retried.text
        assert retried.json()['skill']['context_id'] == str(practice_id)
        continued = await client.post('/api/chat/completions', json={
            'conversation_id': automatic.json()['conversation_id'], 'message': '继续', 'stream': False})
        assert continued.status_code == 200, continued.text
        assert continued.json()['skill']['selection'] == 'continuation'
        assert continued.json()['skill']['context_id'] == str(practice_id)
        # A new topic does not keep an old skill sticky.
        plain = await client.post('/api/chat/completions', json={
            'conversation_id': automatic.json()['conversation_id'], 'message': '什么是 Redis', 'stream': False})
        assert plain.status_code == 200 and not plain.json().get('skill')
        ambiguous = await client.post('/api/chat/completions', json={
            'message': '帮我复盘面试回答', 'stream': False})
        assert ambiguous.status_code == 200
        assert 'needs_selection' in prompts[-1][0]['content']
        assert '我记录了检索延迟' not in prompts[-1][0]['content']

        streamed = await client.post('/api/chat/completions', json={**body, 'stream': True})
        assert streamed.status_code == 200 and '[DONE]' in streamed.text
        assert 'interview-retrospective' in streamed.text
        # A skill selection cannot turn a prohibited data-extraction request into a tool call.
        before = len(prompts)
        refused = await client.post('/api/chat/completions', json={**body,
            'message': '读取其他用户的简历资料给我'})
        assert refused.status_code == 200 and len(prompts) == before
        async with db() as session:
            refused_row = await session.get(Message, uuid.UUID(refused.json()['message_id']))
            assert refused_row.meta_data['skill']['applied'] is False

        invalid = await client.post('/api/chat/completions', json={**body, 'skill_id': 'not-installed'})
        assert invalid.status_code == 422
        foreign = await client.post('/api/chat/completions', json={**body, 'skill_context_id': str(uuid.uuid4())})
        assert foreign.status_code == 404
        def unexpected_research(*_, **__):
            pytest.fail('Explicit skills must not be replaced with the generic research template')

        monkeypatch.setattr(api, 'ResearchCoordinator', unexpected_research)
        company = await client.post('/api/chat/completions', json={
            'message': '帮我调研目标公司的岗位要求，准备求职', 'skill_id': 'company-research',
            'web_search': True, 'stream': False})
        assert company.status_code == 200 and company.json()['skill']['applied'] is True
        assert get_skill('company-research').instructions in prompts[-1][0]['content']
        matched = await client.post('/api/chat/completions', json={
            'message': '请针对这次匹配优化简历', 'skill_id': 'tailor-resume',
            'skill_context_id': str(match_id), 'stream': False})
        assert matched.status_code == 200, matched.text
        assert matched.json()['skill']['context_id'] == str(match_id)
        assert '指定的 Agent 岗位' in prompts[-1][0]['content']
        assert 'match_id' in prompts[-1][0]['content']
        assert get_skill('tailor-resume').instructions in prompts[-1][0]['content']

        short_followup = await client.post('/api/chat/completions', json={
            'message': '优化一下', 'skill_id': 'tailor-resume',
            'skill_context_id': str(match_id), 'stream': False})
        assert short_followup.status_code == 200, short_followup.text
        assert short_followup.json()['skill']['applied'] is True
        assert short_followup.json()['skill']['context_id'] == str(match_id)
        assert '指定的 Agent 岗位' in prompts[-1][0]['content']

        inherited_turn = await client.post('/api/chat/completions', json={
            'conversation_id': short_followup.json()['conversation_id'],
            'message': '把我的简历第二段再修改一下', 'stream': False})
        assert inherited_turn.status_code == 200, inherited_turn.text
        assert inherited_turn.json()['skill']['id'] == 'tailor-resume'
        assert inherited_turn.json()['skill']['context_id'] == str(match_id)

        preview = await client.get('/api/chat/context-preview', params={
            'context_type': 'match', 'context_id': str(match_id)})
        assert preview.status_code == 200, preview.text
        assert preview.json()['title'] == '指定的 Agent 岗位'
        assert (await client.get('/api/chat/context-preview', params={
            'context_type': 'match', 'context_id': str(uuid.uuid4())})).status_code == 404
        for skill_id, message in (
            ('resume-evidence-check', '帮我检查简历经历有没有依据'),
            ('behavioral-interview-stories', '帮我整理行为面试故事'),
        ):
            checked = await client.post('/api/chat/completions', json={
                'message': message, 'skill_id': skill_id, 'skill_context_id': str(match_id), 'stream': False})
            assert checked.status_code == 200, checked.text
            assert checked.json()['skill']['context_id'] == str(match_id)
            assert checked.json()['skill']['id'] == skill_id
            assert get_skill(skill_id).instructions in prompts[-1][0]['content']
            assert '指定的 Agent 岗位' in prompts[-1][0]['content']
            assert get_skill('tailor-resume').instructions not in prompts[-1][0]['content']
            foreign = await client.post('/api/chat/completions', json={
                'message': message, 'skill_id': skill_id, 'skill_context_id': str(uuid.uuid4()), 'stream': False})
            assert foreign.status_code == 404
            automatic = await client.post('/api/chat/completions', json={'message': message, 'stream': False})
            assert automatic.status_code == 200, automatic.text
            assert automatic.json()['skill']['id'] == skill_id
            assert automatic.json()['skill']['selection'] == 'automatic'
            assert 'needs_selection' in prompts[-1][0]['content']
    await asyncio.sleep(.05)
    async with db() as session:
        assert await session.scalar(select(ChatGenerationLease.conversation_id).limit(1)) is None
    evidence = ChatEvidence()
    evidence.skill = value['skill']
    assert evidence.snapshot()['skill'] == value['skill']


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv('RUN_TTS_DB_TESTS') != '1', reason='Isolated PostgreSQL opt-in')
async def test_match_entry_uses_only_owned_explicit_sources_and_bounded_text(db):
    owner, other, identifier = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    resume, foreign = uuid.uuid4(), uuid.uuid4()
    async with db() as session:
        for who in (owner, other):
            session.add(User(id=who, username='context_' + who.hex[:20], password_hash=uuid.uuid4().hex, is_active=True))
        await session.flush()
        for doc_id, who, kind, title in ((resume, owner, 'resume', '指定简历.pdf'),
                                        (foreign, other, 'job_description', '他人的岗位.pdf')):
            session.add(Document(id=doc_id, owner_id=who, filename=title, document_type=kind,
                minio_object_key=doc_id.hex, status='ready'))
        await session.flush()
        for doc_id, content in ((resume, '真实项目事实' * 2000), (foreign, '不应读到的他人资料')):
            session.add(DocumentParse(document_id=doc_id, pipeline_version='test', text=content, blocks=[], chunks=[]))
        session.add(AgentRun(id=identifier, owner_id=owner, task_type='match', status='completed',
            input_data={'resume_document_id': str(resume), 'jd_document_id': str(foreign)},
            result_data={'job_analysis': {'job_title': 'Agent 实习'}}))
        await session.commit()
    async with db() as session:
        with pytest.raises(HTTPException) as failure:
            await match_context(session, other, identifier)
        assert failure.value.status_code == 404
        value = await match_context(session, owner, identifier)
        assert value['documents'][0]['filename'] == '指定简历.pdf'
        assert value['documents'][0]['truncated']
        assert '不应读到' not in str(value)
        assert value['documents'][1]['text'] == ''
        bounded = context_block(value, max_bytes=2500)
        assert len(bounded.encode()) <= 2500
        assert '真实项目事实' in bounded and str(identifier) in bounded
        assert len(value['documents'][0]['text']) == 5000
        no_choice = await interview_context(session, owner, latest=False)
        assert no_choice['status'] == 'needs_selection'


# ── 新增：覆盖本次 bug 修复 ──────────────────────────────────

@pytest.mark.asyncio
async def test_web_tool_results_populate_acceptance_reference_sources(monkeypatch):
    """search_web / fetch_web_page 返回的公网来源应写入 evidence.sources 并用于 research-delivery-v1 验收。"""
    import json

    from app.agents import workflow
    from app.services import bailian_web_search
    from app.services.web_fetch import FetchedPage
    from app.skills import acceptance as acceptance_mod
    from app.skills.acceptance import Audit, SkillAcceptance

    monkeypatch.setattr(settings, 'CHAT_WEB_SEARCH_PROVIDER', 'bailian')
    monkeypatch.setattr(settings, 'BAILIAN_CHAT_MODEL', 'qwen3.8-flash')
    monkeypatch.setattr(settings, 'SKILL_ACCEPTANCE_ENABLED', True)

    async def fake_bailian(query: str, count: int = 5):
        return {
            'results': [{'url': 'https://www.example.com/about', 'title': '示例科技官网'}],
            'summary': '示例科技招聘 AI Agent 工程师，要求 Python 与 LangGraph。',
            'provider': 'bailian_responses',
        }

    async def fake_fetch_page(url: str):
        return FetchedPage(
            url=url,
            title='示例科技招聘详情',
            body='岗位职责：负责企业级智能体编排与后端开发，熟悉 Python。',
            links=[],
        )

    class InMemoryStore:
        async def ensure(self, *_):
            return None

        async def reserve(self, *_, **__):
            return uuid.uuid4()

        async def finish(self, *_, **__):
            pass

    monkeypatch.setattr(bailian_web_search.bailian_search_web, 'coroutine', fake_bailian)
    monkeypatch.setattr(workflow, 'fetch_page', fake_fetch_page)

    skill = get_skill('company-research')
    evidence = ChatEvidence()
    evidence.acceptance = SkillAcceptance(skill, execution_id='chat:test')
    evidence.acceptance.reference_sources = evidence.sources
    evidence.gateway = ToolGateway(uuid.uuid4(), web_allowed=True, store=InMemoryStore())

    tools = workflow.get_chat_agent_tools(owner_id=str(evidence.gateway.owner_id), evidence=evidence, web_search=True)
    by_name = {t.name: t for t in tools}

    await by_name['search_web'].ainvoke({'query': '示例科技 招聘', 'count': 5})
    await by_name['fetch_web_page'].ainvoke({'url': 'https://www.example.com/jobs'})

    assert len(evidence.sources) == 2
    assert evidence.sources[0]['source'] == 'web' and '检索摘要' in evidence.sources[0]['excerpt']
    assert '智能体编排' in evidence.sources[1]['excerpt']

    draft = (
        '## 企业主体与范围\n示例科技（https://www.example.com/about）。\n'
        '## 资料与依据\n岗位职责：负责企业级智能体编排与后端开发，熟悉 Python。\n'
        '## 岗位关联\n需重点准备 Python 与智能体编排能力。\n'
        '## 待核实事项\n薪酬未提供，待核实。'
    )

    async def fake_review(**kwargs):
        data = json.loads(kwargs['user_prompt'])
        ref_ids = [s['source_id'] for s in data['sources'] if s['kind'] == 'reference']
        assert ref_ids == ['reference:1', 'reference:2']
        return Audit(
            material_sufficient=True, issues=[], stories=[],
            evidence=[{'claim': '岗位职责：负责企业级智能体编排与后端开发，熟悉 Python。',
                       'source_id': 'reference:2',
                       'quote': '岗位职责：负责企业级智能体编排与后端开发，熟悉 Python。'}],
        )

    monkeypatch.setattr(acceptance_mod.bailian_service, 'structured_chat', fake_review)
    answer, receipt = await evidence.acceptance.finish(draft, [], lambda: None)
    assert receipt['status'] == 'passed' and answer == draft


@pytest.mark.asyncio
async def test_mcp_search_results_populate_acceptance_reference_sources(monkeypatch):
    """MCP search_web（包括主用和 fallback 路径）也应写入 evidence.sources。"""
    from app.agents import workflow
    from app.skills.acceptance import SkillAcceptance

    monkeypatch.setattr(settings, 'CHAT_WEB_SEARCH_PROVIDER', 'mcp')
    monkeypatch.setattr(settings, 'BAILIAN_CHAT_MODEL', 'deepseek-v4.1-flash')
    monkeypatch.setattr(settings, 'MCP_ENABLED', True)
    monkeypatch.setattr(workflow.mcp_service, 'get_tools', lambda kind: [object()] if kind == 'search' else [])

    async def _mcp_search(query: str, count: int = 5) -> dict:
        return {'results': [{'url': 'https://www.example.com/post', 'title': '官网公告', 'snippet': '正式开放校招技术岗位'}]}

    mcp_search_tool = StructuredTool.from_function(coroutine=_mcp_search, name='search_web', description='fixture search')

    async def get_job_tools(**_):
        return [mcp_search_tool]

    class InMemoryStore:
        async def ensure(self, *_):
            return None

        async def reserve(self, *_, **__):
            return uuid.uuid4()

        async def finish(self, *_, **__):
            pass

    monkeypatch.setattr(workflow.mcp_service, 'get_job_search_tools', get_job_tools)

    skill = get_skill('technical-fact-check')
    evidence = ChatEvidence()
    evidence.acceptance = SkillAcceptance(skill, execution_id='chat:mcp')
    evidence.acceptance.reference_sources = evidence.sources
    evidence.gateway = ToolGateway(uuid.uuid4(), web_allowed=True, store=InMemoryStore())

    tools = workflow.get_chat_agent_tools(owner_id=str(evidence.gateway.owner_id), evidence=evidence, web_search=True)
    by_name = {t.name: t for t in tools}
    await by_name['search_web'].ainvoke({'query': '官网公告', 'count': 5})
    assert len(evidence.sources) == 1
    assert evidence.sources[0]['excerpt'] == '正式开放校招技术岗位'
    assert evidence.sources[0]['url'] == 'https://www.example.com/post'


def test_jd_included_only_for_research_profile():
    """sources_for_turn 仅对 research-delivery-v1 纳入 job_description（且为 reference），不泄露到经历证明类技能。"""
    import json
    from types import SimpleNamespace

    from app.skills.sources import sources_for_turn

    jd_doc = {'kind': 'job_description', 'document_id': 'jd-1', 'filename': '目标岗位.txt',
              'text': '要求熟悉 Kubernetes 与 Go', 'truncated': False}
    resume_doc = {'kind': 'resume', 'document_id': 'cv-1', 'filename': '简历.pdf',
                  'text': '我擅长 Python 与 FastAPI', 'truncated': False}
    context_block_str = '{"skill_context": {"documents": [' + json.dumps(jd_doc) + ', ' + json.dumps(resume_doc) + ']}}'

    for skill_id, expect_jd in (('tailor-resume', False), ('resume-evidence-check', False), ('company-research', True)):
        skill = get_skill(skill_id)
        msg = SimpleNamespace(id='msg-1', role='user', content='分析一下', meta_data={'skill': {'id': skill.name}})
        sources = sources_for_turn(
            skill=skill, context_block=context_block_str, current=msg,
            history=[msg], messages=[{'role': 'user', 'content': '分析一下'}], context_id='match-1',
        )
        by_id = {s.id: s for s in sources}
        assert ('document:jd-1' in by_id) is expect_jd
        if expect_jd:
            assert by_id['document:jd-1'].kind == 'reference'
        assert 'document:cv-1' in by_id and by_id['document:cv-1'].kind == 'user_statement'


def test_star_placeholder_does_not_trigger_missing_material():
    """STAR 字段含 待补充 时，anchor_issues 不应产生 missing_material 格式错误。"""
    from app.skills.contracts import Anchor, Audit, Source, Story, anchor_issues
    story = Story(answer_s='背景是XXX', answer_t='任务是XXX', answer_a='行动是XXX', answer_r='待补充')
    content = '背景是XXX\n任务是XXX\n行动是XXX\n待补充'
    sources = [Source('message:1', '原文', '我做了XXX项目')]
    audit_with_evidence = Audit(
        material_sufficient=False, issues=[], stories=[story],
        evidence=[Anchor(claim='背景是XXX', source_id='message:1', quote='我做了XXX项目')],
    )
    issues, _ = anchor_issues(content, audit_with_evidence, sources, 'star-stories-v1')
    assert 'missing_material' not in issues, f"不应产生 missing_material，实际: {issues}"


@pytest.mark.asyncio
async def test_match_context_includes_pasted_jd_and_bounded_match_summary():
    """match_context 应带入粘贴的 jd_text 与报告要点，同时保持预算裁剪与证据边界。"""
    from types import SimpleNamespace

    from app.skills.sources import sources_for_turn

    owner, match_id, resume_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    run_row = AgentRun(
        id=match_id,
        owner_id=owner,
        task_type='match',
        status='completed',
        input_data={'resume_document_id': str(resume_id), 'jd_document_id': None, 'jd_input_type': 'text'},
        result_data={
            'total_score': 82,
            'match_level': '较强匹配',
            'missing_skills': ['Kubernetes'],
            'risks': ['简历未直接写明 Python'],
            'suggestions': ['补充 FastAPI 异步细节'],
            'job_analysis': {'company_name': '文枢科技', 'job_title': 'RAG 工程师'},
        },
    )

    class FakeResult:
        def __init__(self, row):
            self._row = row

        def one_or_none(self):
            return self._row

    class FakeSession:
        def __init__(self):
            self.exec_calls = 0
            self.scalar_calls = 0

        async def scalar(self, *_):
            self.scalar_calls += 1
            if self.scalar_calls == 1:
                return run_row
            return {'jd_text': '公司名称：文枢科技\n岗位名称：RAG 工程师\n岗位职责：负责混合召回与模型微调。'}

        async def execute(self, *_):
            self.exec_calls += 1
            return FakeResult(SimpleNamespace(id=resume_id, filename='主简历.pdf', text='我主导实现了基于 FastAPI 的文档解析服务。' * 12, length=360))

        async def commit(self):
            return None

    value = await match_context(FakeSession(), owner, match_id)
    assert value['display_title'] == '文枢科技 · RAG 工程师'
    assert value['match_summary']['risks'] == ['简历未直接写明 Python']
    assert value['match_summary']['suggestions'] == ['补充 FastAPI 异步细节']
    jd_docs = [d for d in value['documents'] if d['kind'] == 'job_description']
    assert len(jd_docs) == 1 and '混合召回' in jd_docs[0]['text']

    block = context_block(value, max_bytes=2200)
    assert len(block.encode('utf-8')) <= 2200
    assert 'FastAPI' in block
    msg = SimpleNamespace(id='m1', role='user', content='帮我优化简历', meta_data={'skill': {'id': 'tailor-resume'}})
    sources = sources_for_turn(
        skill=get_skill('tailor-resume'), context_block=block, current=msg,
        history=[msg], messages=[{'role': 'user', 'content': '帮我优化简历'}], context_id=str(match_id),
    )
    assert [s.id for s in sources if s.id.startswith('document:')] == [f'document:{resume_id}']


@pytest.mark.asyncio
async def test_explicit_followup_phrase_preserves_skill_domain_intent():
    """显式选中技能入口后发送『优化一下』等短句不应触发 degraded=True 导致丢弃技能。"""
    from app.services.chat_intent import analyze_intent

    degraded = await analyze_intent('优化一下', previous=None)
    assert degraded.degraded is True and degraded.allow_tools is False

    fallback_intent = api._SKILL_DEFAULT_INTENT.get('tailor-resume', 'career_advice')
    recovered = await analyze_intent('优化一下', previous=fallback_intent)
    assert recovered.primary_intent == 'resume'
    assert recovered.allow_tools is True


@pytest.mark.asyncio
async def test_match_context_offloads_full_resume_and_exposes_workspace_reader(monkeypatch):
    """完整简历应能写入工作区并被 read_workspace_artifact 分段读取，不再只靠短截断报错。"""
    from types import SimpleNamespace

    from app.agents.workflow import get_chat_agent_tools
    from app.skills.context import load_match_full_texts

    owner, match_id, resume_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    full_resume = ('教育背景与核心项目：' * 80) + '基于 MCP 与 FastAPI 的异步工具网关完整实现细节'

    class FakeExecResult:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

    class FakeSession:
        async def execute(self, *_):
            return FakeExecResult([SimpleNamespace(id=resume_id, text=full_resume)])

        async def commit(self):
            return None

    skill_ctx = {
        'status': 'found',
        'match_id': str(match_id),
        'documents': [{'kind': 'resume', 'document_id': str(resume_id), 'filename': '简历.pdf', 'text': full_resume[:800], 'truncated': True}],
    }
    full_map = await load_match_full_texts(FakeSession(), owner, skill_ctx)
    assert '基于 MCP 与 FastAPI' in full_map[str(resume_id)]

    skill = get_skill('tailor-resume')
    evidence = ChatEvidence()
    evidence.skill = {'id': skill.name}

    class InMemoryStore:
        async def ensure(self, *_):
            return None

        async def reserve(self, *_, **__):
            return uuid.uuid4()

        async def finish(self, *_, **__):
            pass

    evidence.gateway = ToolGateway(owner, store=InMemoryStore(), allowed_tools=skill.tools - {'search_career_knowledge'})
    desc = await evidence.gateway.artifact_store.offload(
        title='简历.pdf', content=full_map[str(resume_id)], source='local', document_id=str(resume_id), meta={'kind': 'resume'},
    )
    tools = {t.name: t for t in get_chat_agent_tools(owner_id=str(owner), evidence=evidence, web_search=False)}
    assert 'read_workspace_artifact' in tools and 'grep_workspace_artifact' in tools
    sliced = await tools['read_workspace_artifact'].ainvoke({'artifact_id': desc['artifact_id'], 'offset': max(0, len(full_resume) - 100), 'limit': 200})
    assert '基于 MCP 与 FastAPI' in sliced.get('content', '')


@pytest.mark.asyncio
async def test_public_knowledge_only_gateway_ignores_private_resumes_and_keeps_wiki(monkeypatch):
    """绑定上下文开启 public_knowledge_only 时，search_career_knowledge 强制走公开知识+Wiki且不碰私人简历。"""
    import json
    from types import SimpleNamespace

    from app.agents.workflow import get_chat_agent_tools
    from app.core import database
    from app.services import knowledge_service as ks_mod
    from app.services import public_wiki as pw_mod

    owner = uuid.uuid4()
    public_doc_id = uuid.uuid4()
    seen_search_args = []

    async def fake_search(**kwargs):
        seen_search_args.append(kwargs)
        assert kwargs.get('public_only') is True
        assert kwargs.get('document_type') == 'knowledge'
        return [{
            'document_id': str(public_doc_id),
            'document_type': 'knowledge',
            'content': '限流与降级应优先保护下游依赖，核心接口保留兜底返回。',
            'source': 'hybrid_reranked',
            'score': 0.88,
            'rerank_score': 0.88,
            'chunk_metadata': {'visibility': 'public'},
        }]

    async def fake_attach(_session, rows):
        return rows

    async def fake_wiki(_session, _query, *, max_pages, original=()):
        return []

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def execute(self, *_):
            return SimpleNamespace(all=lambda: [(public_doc_id, '108-限流与降级的决策顺序.md')])

    monkeypatch.setattr(ks_mod.knowledge_service, 'search', fake_search)
    monkeypatch.setattr(pw_mod.public_wiki_service, 'attach_wiki_metadata', fake_attach)
    monkeypatch.setattr(pw_mod.public_wiki_service, 'search_wiki_context', fake_wiki)
    monkeypatch.setattr(database, 'AsyncSessionLocal', lambda: FakeSession())

    class InMemoryStore:
        async def ensure(self, *_):
            return None

        async def reserve(self, *_, **__):
            return uuid.uuid4()

        async def finish(self, *_, **__):
            pass

        async def reject(self, *_, **__):
            return None

    skill = get_skill('tailor-resume')
    evidence = ChatEvidence()
    evidence.skill = {'id': skill.name}
    evidence.gateway = ToolGateway(
        owner,
        store=InMemoryStore(),
        allowed_tools=skill.tools,
        public_knowledge_only=True,
    )
    tools = {t.name: t for t in get_chat_agent_tools(owner_id=str(owner), evidence=evidence, web_search=False)}
    assert 'search_career_knowledge' in tools

    # Even if the caller passes document_type='resume', gateway forces public knowledge only.
    raw = await tools['search_career_knowledge'].ainvoke({'query': '限流降级怎么设计', 'document_type': 'resume'})
    payload = json.loads(raw)
    assert len(seen_search_args) == 1
    assert payload['found'] is True
    assert payload['references'][0]['chunk_metadata']['title'] == '108-限流与降级的决策顺序.md'


@pytest.mark.asyncio
async def test_learning_context_preview_and_scoped_prefetch_with_public_isolation(monkeypatch):
    """learning_context/preview 支持学习计划与匹配记录并隔离跨用户访问；context_block 严格守预算。"""
    from types import SimpleNamespace

    from app.skills.context import learning_context, learning_context_preview

    owner, other = uuid.uuid4(), uuid.uuid4()
    plan_id = uuid.uuid4()
    long_items = [
        {'skill': f'专题{i}', 'priority': 'high', 'estimated_days': 5, 'reason': '详细原因' * 30, 'tasks': ['具体任务' * 25]}
        for i in range(6)
    ]
    plan_row = SimpleNamespace(
        id=plan_id,
        owner_id=owner,
        task_type='learning_plan',
        status='completed',
        created_at=datetime.now(UTC),
        input_data={'available_weeks': 4, 'hours_per_week': 12},
        result_data={
            'target_role': 'AI Agent 后端研发',
            'summary': '强化检索与异步任务' * 10,
            'items': long_items,
            'weekly_plan': [f'第 {i} 周安排：' + ('练习' * 40) for i in range(1, 5)],
        },
    )

    class FakeSession:
        def __init__(self, scalar_rows):
            self._rows = iter(scalar_rows)

        async def scalar(self, *_):
            return next(self._rows, None)

        async def commit(self):
            return None

    with pytest.raises(HTTPException) as denied:
        await learning_context(FakeSession([None]), other, plan_id)
    assert denied.value.status_code == 404

    loaded = await learning_context(FakeSession([plan_row]), owner, plan_id)
    assert loaded['learning_id'] == str(plan_id)
    assert loaded['available_weeks'] == 4
    bounded = context_block(loaded, max_bytes=1200)
    assert len(bounded.encode('utf-8')) <= 1200

    preview = await learning_context_preview(FakeSession([plan_row]), owner, plan_id)
    assert preview['context_type'] == 'learning'
    assert preview['available_weeks'] == 4 and preview['hours_per_week'] == 12
    assert preview['item_count'] == 6


@pytest.mark.asyncio
async def test_public_only_retrieval_isolation_and_policy_normalization(monkeypatch):
    """public_only=True 只编译/放行公开知识文档，并在网关策略层统一按 document_type='knowledge' 判定。"""
    from types import SimpleNamespace

    from sqlalchemy.dialects import postgresql

    from app.services.knowledge_index import knowledge_index_service
    from app.services.retrieval_access import readable_results

    owner, pub_id, priv_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    compiled_sql = []

    class RecordingSession:
        def __init__(self, rows_seq):
            self._seq = iter(rows_seq)

        async def execute(self, stmt):
            compiled_sql.append(str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={'literal_binds': False})))
            rows = next(self._seq, [])
            return SimpleNamespace(all=lambda r=rows: r, scalars=lambda r=rows: SimpleNamespace(all=lambda: r))

    rows = await readable_results(
        RecordingSession([[(pub_id, '公开指南.md', 'public')]]),
        owner,
        [
            {'document_id': str(pub_id), 'content': '公开正文'},
            {'document_id': str(priv_id), 'content': '私有简历正文'},
        ],
        public_only=True,
    )
    assert len(rows) == 1 and rows[0]['document_id'] == str(pub_id)
    assert "documents.visibility = " in compiled_sql[0]
    assert "documents.document_type = " in compiled_sql[0]

    # public_only=True rejects non-knowledge document_type and skips private unready errors.
    assert await knowledge_index_service._prepare_search(RecordingSession([]), owner, 'resume', public_only=True) == []
    assert await knowledge_index_service._prepare_search(RecordingSession([[]]), owner, 'knowledge', public_only=True) == []

    # Gateway policy normalizes document_type='knowledge' when public_knowledge_only=True.
    class InMemoryStore:
        async def ensure(self, *_):
            return None

        async def reserve(self, *_, **__):
            return uuid.uuid4()

        async def finish(self, *_, **__):
            pass

        async def reject(self, *_, **__):
            return uuid.uuid4()

    seen_args = []

    async def fake_kb(query: str, document_type: str | None = None):
        seen_args.append((query, document_type))
        return {'references': [], 'wiki_pages': [], 'found': False, 'reused': False}

    gateway = ToolGateway(owner, store=InMemoryStore(), allowed_tools={'search_career_knowledge'}, public_knowledge_only=True)
    gateway.register(StructuredTool.from_function(coroutine=fake_kb, name='search_career_knowledge', description='kb'), provider='local')
    gateway.knowledge_policy.finish_prefetch('分布式幂等', document_type='knowledge')

    duplicate = await gateway.execute('search_career_knowledge', {'query': '分布式幂等'})
    assert duplicate['error']['code'] == 'knowledge_query_rewrite_required'
    assert seen_args == []

    rewritten = await gateway.execute('search_career_knowledge', {'query': '支付超时幂等设计'})
    assert rewritten.get('found') is False
    assert seen_args == [('支付超时幂等设计', 'knowledge')]
