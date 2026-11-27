"""Harness engineering upgrades: offloading, bounded parallel subagents, and sandbox DOCX/PDF verification."""
from __future__ import annotations

import asyncio
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from langchain_core.tools import StructuredTool
from sqlalchemy import delete, func, select

from app.agents import workflow
from app.api import chat_api, executions_api
from app.core.config import settings
from app.core.database import get_db
from app.core.execution_context import ExecutionContext, execution_context
from app.core.models import AuthSession, ChatArtifact, Conversation, ExecutionSpan, User
from app.security.auth import operation_user, token_hash
from app.services import credits
from app.services.chat_evidence import ChatEvidence
from app.services.chat_workspace import build_and_verify_document
from app.services.context_offload import ContextArtifactStore
from app.services.research import ResearchCoordinator, append_research_context
from app.services.subagent_runtime import SubagentCoordinator
from app.services.task_workspace import workspace_view
from app.services.tool_gateway import ToolGateway
from app.services.workspace_protocol import MAX_RICH_FILE_BYTES, decode_files, validate_document_spec
from app.skills import acceptance as acceptance_mod
from app.skills.contracts import Audit
from app.skills.registry import get_skill


class _InMemoryToolStore:
    async def ensure(self, _):
        return None

    async def reserve(self, *_, **__):
        return uuid.uuid4()

    async def finish(self, *_, **__):
        pass

    async def reject(self, *_, **__):
        return uuid.uuid4()

    async def reuse(self, *_, **__):
        pass

    async def claim_plan(self, *_):
        return uuid.uuid4()

    async def release_plan(self, *_):
        pass

    async def plan(self, *_, value=None, **__):
        return value or {}


@pytest.mark.asyncio
async def test_context_offloading_read_grep_and_acceptance_linkage(monkeypatch):
    from app.services import bailian_web_search

    tail_fact = '实测在 4000 并发下 P99 延迟从 920ms 降至 185ms，并通过双阶段幂等校验。'
    long_body = ('# 企业工程实践\n' + ('常规背景介绍与架构概述。\n' * 260) + '\n' + tail_fact + '\n')
    assert len(long_body.encode('utf-8')) > settings.TOOL_OFFLOAD_INLINE_BYTES

    async def fake_fetch_page(url: str):
        return SimpleNamespace(url=url, title='官方架构白皮书', body=long_body, links=[])

    async def fake_search(query: str, count: int = 5):
        return {'results': []}

    monkeypatch.setattr(workflow, 'fetch_page', fake_fetch_page)
    monkeypatch.setattr(bailian_web_search.bailian_search_web, 'coroutine', fake_search)

    skill = get_skill('company-research')
    evidence = ChatEvidence()
    evidence.acceptance = acceptance_mod.SkillAcceptance(skill, execution_id='chat:offload')
    evidence.acceptance.reference_sources = evidence.sources
    evidence.gateway = ToolGateway(uuid.uuid4(), web_allowed=True, store=_InMemoryToolStore(), allowed_tools=skill.tools)

    tools = {
        t.name: t
        for t in workflow.get_chat_agent_tools(owner_id=str(evidence.gateway.owner_id), evidence=evidence, web_search=True)
    }
    assert {'read_workspace_artifact', 'grep_workspace_artifact'} <= set(tools)

    fetched = await tools['fetch_web_page'].ainvoke({'url': 'https://www.example.com/whitepaper'})
    assert fetched['truncated'] is True
    assert tail_fact not in fetched['content']
    artifact_id = fetched['offloaded']['artifact_id']

    hits = await tools['grep_workspace_artifact'].ainvoke({'artifact_id': artifact_id, 'query': 'P99 延迟'})
    assert hits['hit_count'] >= 1
    assert tail_fact in hits['hits'][0]['snippet']

    offset = max(0, hits['hits'][0]['offset'] - 40)
    sliced = await tools['read_workspace_artifact'].ainvoke({'artifact_id': artifact_id, 'offset': offset, 'limit': 600})
    assert tail_fact in sliced['content']

    # Anchor from offloaded slice must pass SkillAcceptance verification without failing quote match.
    draft = (
        '## 企业主体与范围\n示例团队（https://www.example.com/whitepaper）。\n'
        f'## 资料与依据\n{tail_fact}\n'
        '## 岗位关联\n需掌握高并发幂等设计与性能压测方法。\n'
        '## 待核实事项\n团队具体在招人数尚未公开。'
    )

    async def fake_review(**kwargs):
        data = json.loads(kwargs['user_prompt'])
        matched_source = next(s for s in data['sources'] if tail_fact in s['text'])
        return Audit(
            material_sufficient=True,
            issues=[],
            stories=[],
            evidence=[{'claim': tail_fact, 'source_id': matched_source['source_id'], 'quote': tail_fact}],
        )

    monkeypatch.setattr(acceptance_mod.bailian_service, 'structured_chat', fake_review)
    answer, receipt = await evidence.acceptance.finish(draft, [], lambda: None)
    assert receipt['status'] == 'passed' and answer == draft


@pytest.mark.asyncio
async def test_context_artifact_store_enforces_scope_isolation():
    fake_redis: dict[str, str] = {}

    class MemRedis:
        async def set(self, k, v, ex=None):
            fake_redis[k] = v

        async def get(self, k):
            return fake_redis.get(k)

    async def get_mem():
        return MemRedis()

    owner_a, owner_b, scope = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    store_a = ContextArtifactStore(owner_a, scope, redis_factory=get_mem)
    desc = await store_a.offload(title='私有文档', content='重要项目细节 ' * 80, source='local', document_id='doc-1')
    assert desc['artifact_id'] == 'art_1'

    # Different owner sharing same scope_id cannot read owner_a's artifact even from shared Redis.
    store_b = ContextArtifactStore(owner_b, scope, redis_factory=get_mem)
    assert (await store_b.read_slice('art_1'))['error']['code'] == 'artifact_not_found'
    # Same owner + same scope on a cold worker instance can recover from Redis.
    store_a_cold = ContextArtifactStore(owner_a, scope, redis_factory=get_mem)
    recovered = await store_a_cold.read_slice('art_1', offset=0, limit=300)
    assert '重要项目细节' in recovered['content']


@pytest.mark.asyncio
async def test_parallel_subagents_run_concurrently_enforce_scope_and_record_spans(db, monkeypatch):
    owner = uuid.uuid4()
    async with db() as session:
        session.add(User(id=owner, username='sub_' + owner.hex[:16], password_hash=uuid.uuid4().hex, is_active=True))
        await session.commit()

    monkeypatch.setattr(credits, 'AsyncSessionLocal', db)
    from app.services import execution_tracing
    monkeypatch.setattr(execution_tracing, 'AsyncSessionLocal', db)

    active = 0
    peak = 0

    async def fake_child(*, index, spec, child_web, tool_names, gateway):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.05)
            if index == 2:
                raise TimeoutError('simulated timeout')
            return {
                'summary': f'{spec.topic}：核实核心架构摘要。',
                'references': [{
                    'source': 'web' if child_web else 'local',
                    'url': f'https://www.example.com/{index}' if child_web else None,
                    'document_id': '' if child_web else 'doc-1',
                    'content': f'{spec.topic} 证据正文',
                    'chunk_metadata': {'title': spec.topic, 'visibility': 'public'},
                }],
            }
        finally:
            active -= 1

    evidence = ChatEvidence()
    evidence.gateway = ToolGateway(owner, web_allowed=True, store=_InMemoryToolStore())
    coord = SubagentCoordinator(owner_id=str(owner), parent_evidence=evidence, runner_fn=fake_child)
    token = execution_context.set(ExecutionContext(owner, f'chat:{uuid.uuid4()}'))
    try:
        out = await coord.fan_out([
            {'topic': '主营业务', 'query': '主营产品与收入', 'mode': 'web'},
            {'topic': '面试口碑', 'query': '技术面试流程', 'mode': 'web'},
            {'topic': '本地简历对应', 'query': '简历项目关键词', 'mode': 'knowledge'},
        ])
    finally:
        execution_context.reset(token)

    assert peak >= 2
    assert out['status'] == 'partial' and out['task_count'] == 3
    statuses = {row['topic']: row['status'] for row in out['digests']}
    assert statuses == {'主营业务': 'completed', '面试口碑': 'failed', '本地简历对应': 'completed'}
    assert len(evidence.sources) == 2

    # Web subagent denied when web_allowed=False; nested depth >= 1 always rejected.
    evidence_noweb = ChatEvidence()
    evidence_noweb.gateway = ToolGateway(owner, web_allowed=False, store=_InMemoryToolStore())
    denied = await SubagentCoordinator(owner_id=str(owner), parent_evidence=evidence_noweb, runner_fn=fake_child).fan_out([
        {'topic': '联网任务', 'query': '公司官网', 'mode': 'web'},
    ])
    assert denied['error']['code'] == 'permission_denied'
    nested = await SubagentCoordinator(owner_id=str(owner), parent_evidence=evidence, depth=1, runner_fn=fake_child).fan_out([
        {'topic': '嵌套', 'query': '不可允许', 'mode': 'knowledge'},
    ])
    assert nested['error']['code'] == 'permission_denied'

    async with db() as session:
        spans = (await session.scalars(select(ExecutionSpan).where(ExecutionSpan.kind == 'subagent'))).all()
        assert len(spans) == 3
        assert sum(1 for s in spans if s.status == 'completed') == 2


@pytest.mark.asyncio
async def test_research_coordinator_runs_local_and_web_in_parallel_and_preserves_offload_id():
    gateway = ToolGateway(uuid.uuid4(), web_allowed=True, store=_InMemoryToolStore())
    active = 0
    peak = 0
    tail_marker = '分布式事务幂等控制关键段落'
    long_page = ('岗位职责\n' + ('开发高性能智能体系统与微服务接口。\n' * 220) + '\n' + tail_marker)

    async def fake_local(query: str):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.05)
            return {'references': [{'document_id': 'doc-1', 'content': '本地参考片段'}]}
        finally:
            active -= 1

    async def fake_search(query: str, count: int = 5):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.05)
            return {
                'results': [
                    {'url': 'https://www.alpha.example.com/docs', 'title': 'Alpha'},
                    {'url': 'https://www.beta.example.org/docs', 'title': 'Beta'},
                ]
            }
        finally:
            active -= 1

    async def fake_fetch(url: str):
        return {'url': url, 'title': url, 'content': long_page}

    gateway.register(StructuredTool.from_function(coroutine=fake_local, name='search_career_knowledge', description='k'), provider='local')
    gateway.register(StructuredTool.from_function(coroutine=fake_search, name='search_web', description='s'), provider='bailian')
    gateway.register(StructuredTool.from_function(coroutine=fake_fetch, name='fetch_web_page', description='f'), provider='http')

    coord = ResearchCoordinator(gateway, 'LangGraph RAG 架构对比', include_local=True)
    plan = await coord.run()
    assert peak == 2
    assert plan['status'] == 'completed' and len(plan['evidence']) == 2
    assert all(row.get('artifact_id') for row in plan['evidence'])

    evidence = ChatEvidence()
    messages, sufficient = append_research_context(
        [{'role': 'system', 'content': 'sys\n【本轮可用工具名称】{"available_tools":["fetch_web_page"]}'},
         {'role': 'user', 'content': 'LangGraph RAG 架构对比'}],
        evidence,
        plan,
    )
    assert sufficient is True
    payload = json.loads(messages[-1]['content'])
    assert all('artifact_id' in item for item in payload['research_evidence'])


@pytest.mark.asyncio
async def test_sandbox_document_build_overflow_loop_and_download_isolation(db):
    owner, other = uuid.uuid4(), uuid.uuid4()
    conv_id, scope_id = uuid.uuid4(), uuid.uuid4()
    tok_owner, tok_other = uuid.uuid4().hex, uuid.uuid4().hex

    async with db() as session:
        for u, tok in ((owner, tok_owner), (other, tok_other)):
            session.add(User(id=u, username='art_' + u.hex[:16], password_hash=uuid.uuid4().hex, is_active=True))
            await session.flush()
            session.add(AuthSession(user_id=u, token_hash=token_hash(tok),
                                    expires_at=datetime.now(UTC) + timedelta(minutes=5)))
        session.add(Conversation(id=conv_id, owner_id=owner, user_id=str(owner), title='简历优化', model='qwen', meta_data={}))
        await session.commit()

    import base64
    import hashlib
    import io
    import zipfile

    def fake_pdf(page_count: int) -> bytes:
        return b'%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n'

    def fake_docx() -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as zf:
            zf.writestr('[Content_Types].xml', '<Types/>')
            zf.writestr('word/document.xml', '<document/>')
        return buf.getvalue()

    def build_mock_render(page_count: int):
        async def _render(o, r, payload):
            verif = {
                'verified': True,
                'status': 'layout_overflow' if page_count > payload['spec']['max_pages'] else 'passed',
                'pdf': {'page_count': page_count, 'fits_max_pages': page_count <= payload['spec']['max_pages']},
            }
            raw_map = {
                'artifacts/document.md': '# 简历\n'.encode(),
                'artifacts/document.docx': fake_docx(),
                'artifacts/document.pdf': fake_pdf(page_count),
                'artifacts/verification.json': json.dumps(verif).encode('utf-8'),
            }
            files = [{'path': k, 'data': base64.b64encode(v).decode(), 'sha256': hashlib.sha256(v).hexdigest()}
                     for k, v in raw_map.items()]
            return {'version': 2, 'files': files, 'verification': verif}
        return _render

    spec = validate_document_spec({
        'title': '后端工程师简历',
        'template': 'resume',
        'formats': ['docx', 'pdf'],
        'max_pages': 1,
        'sections': [{'heading': '项目经历', 'paragraphs': [], 'bullets': ['优化吞吐 40%']}],
    })

    # 1st attempt overflows 2 pages -> returns layout_overflow hint.
    out1, _ = await build_and_verify_document(
        owner_id=owner, conversation_id=conv_id, scope_id=scope_id, spec=spec,
        session_factory=db, render_fn=build_mock_render(2),
    )
    assert out1['status'] == 'layout_overflow' and '超出目标页数' in out1['hint']

    # 2nd attempt fits 1 page -> replaces previous artifacts for the same scope and passes.
    out2, artifacts2 = await build_and_verify_document(
        owner_id=owner, conversation_id=conv_id, scope_id=scope_id, spec=spec,
        session_factory=db, render_fn=build_mock_render(1),
    )
    assert out2['status'] == 'passed'
    pdf_art = next(a for a in artifacts2 if a['path'].endswith('.pdf'))

    app = FastAPI()
    app.include_router(chat_api.router, prefix='/api')

    async def database():
        async with db() as s:
            yield s

    app.dependency_overrides[get_db] = database
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        ok = await client.get(f"/api/chat/artifacts/{pdf_art['id']}", headers={'Authorization': f'Bearer {tok_owner}'})
        assert ok.status_code == 200 and ok.content.startswith(b'%PDF-')
        assert ok.headers['X-Content-Type-Options'] == 'nosniff'
        assert ok.headers['Cache-Control'] == 'no-store'

        denied = await client.get(f"/api/chat/artifacts/{pdf_art['id']}", headers={'Authorization': f'Bearer {tok_other}'})
        assert denied.status_code == 404

    async with db() as session:
        await session.execute(delete(Conversation).where(Conversation.id == conv_id))
        await session.commit()
        assert await session.scalar(select(func.count()).select_from(ChatArtifact)) == 0


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv('RUN_WORKSPACE_DOCKER_TEST') != '1', reason='Requires built workspace image and Docker')
async def test_real_docker_rich_workspace_export_and_document_overflow(db, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    from deploy.sandbox.admission import ContainerPool
    from deploy.sandbox.workspace import router as ws_router
    from test_task_workspace import seed

    from app.services import workspace_runtime
    from app.services.mcp_container_config import DOCKER_ENV

    store, owner, _, run_id = await seed(db)
    await store.enqueue(owner, run_id, bundle='rich')
    claim = await store.claim_next()
    assert claim['payload']['version'] == 2 and claim['payload']['action'] == 'export_report'

    real_exec = asyncio.create_subprocess_exec

    async def cleanup(name):
        process = await real_exec('docker', 'rm', '-f', name, env=DOCKER_ENV,
                                  stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await process.wait()

    runner_app = FastAPI()
    runner_app.include_router(ws_router(ContainerPool(1, 1), cleanup))
    transport = httpx.ASGITransport(app=runner_app)
    monkeypatch.setattr(workspace_runtime.httpx, 'AsyncHTTPTransport', lambda **_: transport)

    await workspace_runtime.export_workspace(claim, store)
    async with db() as session:
        view = await workspace_view(session, owner, run_id)
        assert view['status'] == 'ready' and view['bundle'] == 'rich'
        paths = {f['path'] for f in view['files']}
        assert {'reports/report.docx', 'reports/report.pdf', 'reports/verification.json'}.issubset(paths)
        assert len(paths) == 7

    # Verify PDF & DOCX downloads have binary content-type without bogus charset=utf-8 and real bytes.
    pdf_item = next(f for f in view['files'] if f['path'] == 'reports/report.pdf')
    docx_item = next(f for f in view['files'] if f['path'] == 'reports/report.docx')
    exec_app = FastAPI()
    exec_app.include_router(executions_api.router, prefix='/api')

    async def _get_db():
        async with db() as s:
            yield s

    async with db() as s:
        user = await s.get(User, owner)
    exec_app.dependency_overrides[get_db] = _get_db
    exec_app.dependency_overrides[operation_user] = lambda: user
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=exec_app), base_url='http://test') as client:
        pdf_res = await client.get(f"/api/executions/run:{run_id}/workspace/files/{pdf_item['id']}")
        assert pdf_res.status_code == 200 and pdf_res.content.startswith(b'%PDF-')
        assert 'charset' not in pdf_res.headers['content-type']
        docx_res = await client.get(f"/api/executions/run:{run_id}/workspace/files/{docx_item['id']}")
        assert docx_res.status_code == 200 and docx_res.content.startswith(b'PK\x03\x04')

    # Verify interactive build_document catches real 2-page PDF overflow against max_pages=1 in Docker.
    conv_id, scope_id = uuid.uuid4(), uuid.uuid4()
    async with db() as s:
        s.add(Conversation(id=conv_id, owner_id=owner, user_id=str(owner), title='沙箱测试', model='qwen', meta_data={}))
        await s.commit()

    async def runner_call(owner_uuid, run_uuid, payload):
        async with httpx.AsyncClient(transport=transport, base_url='http://sandbox', timeout=25) as client:
            resp = await client.post('/workspace/render', json={
                'owner_id': str(owner_uuid), 'run_id': str(run_uuid), 'generation': 1, 'payload': payload,
            })
            resp.raise_for_status()
            return resp.json()

    big_spec = {
        'title': '长篇后端简历',
        'template': 'resume',
        'formats': ['docx', 'pdf'],
        'max_pages': 1,
        'sections': [
            {'heading': f'项目经历 {i}', 'paragraphs': ['负责核心分布式系统设计与高并发性能调优。'] * 6,
             'bullets': ['推动 P99 延迟优化与自动化回归。'] * 5}
            for i in range(1, 5)
        ],
    }
    overflow_out, _ = await build_and_verify_document(
        owner_id=owner, conversation_id=conv_id, scope_id=scope_id, spec=big_spec,
        session_factory=db, render_fn=runner_call,
    )
    assert overflow_out['status'] == 'layout_overflow'
    assert overflow_out['verification']['pdf']['page_count'] >= 2

    # Validate rich decode guard enforces larger quota boundary properly.
    with pytest.raises(ValueError):
        decode_files([{'path': 'reports/report.md', 'data': 'x' * (MAX_RICH_FILE_BYTES * 2), 'sha256': '0' * 64}])
