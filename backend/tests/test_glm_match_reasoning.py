"""GLM structured requests carry explicit effort and workflow-specific output budgets."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

from app.core.config import Settings, settings
from app.services.bailian import BailianService
from app.services.execution_manifest import capture_manifest, compatible


@pytest.mark.asyncio
@pytest.mark.parametrize('model', ['glm-5.3', 'ZHIPU/GLM-5.3'])
@pytest.mark.parametrize('task', ['match', 'plan'])
async def test_glm_wire_request_uses_low_and_retains_8192_cap(monkeypatch, model, task):
    monkeypatch.setattr(settings, 'BAILIAN_CHAT_MODEL', model)
    monkeypatch.setattr(settings, 'GLM_MATCH_REASONING_EFFORT', 'low')
    monkeypatch.setattr(settings, 'MODEL_MAX_OUTPUT_TOKENS', 8192)
    # Qwen's thinking switch must not leak into an always-thinking GLM request.
    monkeypatch.setattr(settings, 'MATCH_ENABLE_THINKING', False)
    client = BailianService()
    request = AsyncMock(return_value=SimpleNamespace(choices=[SimpleNamespace(
        finish_reason='stop', message=SimpleNamespace(content='{"ok":true}'))]))
    monkeypatch.setattr(client, '_chat_retry', request)
    class Result(BaseModel):
        ok: bool
    options = settings.match_model_options if task == 'match' else settings.plan_model_options
    result = await client.structured_chat(system_prompt='Return JSON', user_prompt='test',
        response_model=Result, **options)
    assert result.ok
    params = request.call_args.kwargs
    assert params['model'] == model and params['reasoning_effort'] == 'low'
    assert params['max_tokens'] == 8192
    assert params['response_format'] == {'type': 'json_object'}
    assert 'extra_body' not in params and 'enable_thinking' not in params


@pytest.mark.asyncio
async def test_interview_node_sends_the_larger_output_budget(monkeypatch):
    from app.agents import workflow

    monkeypatch.setattr(settings, 'BAILIAN_CHAT_MODEL', 'glm-5.3')
    monkeypatch.setattr(settings, 'MODEL_MAX_OUTPUT_TOKENS', 8192)
    monkeypatch.setattr(settings, 'INTERVIEW_MODEL_MAX_OUTPUT_TOKENS', 12288)
    question = {
        'question': '如何验证检索质量？',
        'question_type': '技术题',
        'purpose': '考察检索评测方法',
        'answer_points': ['标注查询和相关文档', '比较 Top-K 命中率', '复盘漏召回的查询'],
    }
    reply = SimpleNamespace(choices=[SimpleNamespace(
        finish_reason='stop',
        message=SimpleNamespace(content=json.dumps({'questions': [question]})),
    )])
    request = AsyncMock(return_value=reply)
    monkeypatch.setattr(workflow.bailian_service, '_chat_retry', request)

    result = await workflow.interview_agent({
        'match_report': {
            'total_score': 80,
            'match_level': '良好',
            'scores': dict.fromkeys(('skill', 'experience', 'responsibility', 'education', 'bonus'), 80),
            'resume_analysis': {},
            'job_analysis': {'job_title': 'RAG 开发实习生'},
        },
        'question_count': 1,
    })

    assert result['result']['questions'] == [question]
    request.assert_awaited_once()
    assert request.call_args.kwargs['max_tokens'] == 12288
    assert request.call_args.kwargs['reasoning_effort'] == 'low'


@pytest.mark.asyncio
async def test_resume_and_jd_nodes_forward_low_to_structured_extraction(monkeypatch):
    from app.agents import workflow
    from app.core.schemas import JobAnalysis, ResumeAnalysis
    monkeypatch.setattr(settings, 'BAILIAN_CHAT_MODEL', 'glm-5.3')
    monkeypatch.setattr(settings, 'GLM_MATCH_REASONING_EFFORT', 'low')
    requests = []
    async def structured(**kwargs):
        requests.append(kwargs)
        return ResumeAnalysis() if kwargs['response_model'] is ResumeAnalysis else JobAnalysis(job_title='test')
    async def compute(**kwargs):
        return await kwargs['compute'](), False
    monkeypatch.setattr(workflow.bailian_service, 'structured_chat', structured)
    monkeypatch.setattr(workflow.analysis_cache, 'get_or_compute', compute)
    config = {'configurable': {'owner_id': 'test'}}
    assert 'resume_analysis' in await workflow.resume_agent({'resume_text': 'test'}, config)
    assert 'job_analysis' in await workflow.jd_agent({'jd_text': 'test'}, config)
    assert len(requests) == 2
    assert all(r['reasoning_effort'] == 'low' and 'enable_thinking' not in r for r in requests)


def test_effort_changes_invalidate_extraction_cache_and_run_manifest(monkeypatch):
    from app.core.schemas import ResumeAnalysis
    from app.services.analysis_cache import analysis_cache
    monkeypatch.setattr(settings, 'BAILIAN_CHAT_MODEL', 'glm-5.3')
    args = {'owner_id': 'test', 'kind': 'resume', 'text': 'same', 'system_prompt': 'same',
            'prompt_version': 'test', 'response_model': ResumeAnalysis}
    monkeypatch.setattr(settings, 'GLM_MATCH_REASONING_EFFORT', 'high')
    old_manifest, old_key = capture_manifest('match'), analysis_cache.key(**args)
    monkeypatch.setattr(settings, 'GLM_MATCH_REASONING_EFFORT', 'low')
    new_manifest = capture_manifest('match')
    assert not compatible(old_manifest, new_manifest)
    assert analysis_cache.key(**args) != old_key
    assert new_manifest['generation']['options'] == {'reasoning_effort': 'low'}


def test_plan_options_respect_provider_and_are_saved_in_the_manifest(monkeypatch):
    qwen = Settings(_env_file=None, BAILIAN_CHAT_MODEL='qwen3.8-flash', MATCH_REASONING_EFFORT='none')
    assert qwen.match_model_options == {'reasoning_effort': 'none'}
    glm = Settings(_env_file=None, BAILIAN_CHAT_MODEL='glm-5.3')
    assert glm.match_model_options == {'reasoning_effort': 'low'}
    assert qwen.plan_model_options == {'reasoning_effort': 'none'}
    assert glm.plan_model_options == {'reasoning_effort': 'low'}
    monkeypatch.setattr(settings, 'BAILIAN_CHAT_MODEL', 'glm-5.3')
    monkeypatch.setattr(settings, 'MODEL_MAX_OUTPUT_TOKENS', 8192)
    monkeypatch.setattr(settings, 'INTERVIEW_MODEL_MAX_OUTPUT_TOKENS', 12288)
    for task, output_limit in [('interview', 12288), ('learning', 8192)]:
        assert capture_manifest(task)['generation'] == {
            'options': glm.plan_model_options,
            'max_output_tokens': output_limit,
        }


def test_chat_agent_carries_low_in_the_glm_payload(monkeypatch):
    from app.agents import workflow

    monkeypatch.setattr(settings, 'BAILIAN_CHAT_MODEL', 'glm-5.3')
    monkeypatch.setattr(settings, 'DASHSCOPE_API_KEY', 'test')
    monkeypatch.setattr(workflow, 'create_react_agent', lambda model, tools: model)
    model = workflow.get_chat_mcp_agent()
    assert model._default_params['reasoning_effort'] == 'low'
    assert 'enable_thinking' not in model._default_params
