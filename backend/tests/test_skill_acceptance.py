"""Acceptance checks use deterministic fixtures, never real model/API credits."""
import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.core.limits import BudgetExceeded
from app.services.chat_lease import ChatLeaseLost
from app.services.credits import InsufficientCredits
from app.skills import acceptance as acceptance
from app.skills.acceptance import Audit, SkillAcceptance, Source, anchor_issues, sources_for_turn, structure_issues
from app.skills.context import context_block
from app.skills.registry import acceptance_spec, catalog, get_skill

FACT = '我负责异步任务队列和失败重试，实现了按用户隔离的文档处理。'
DRAFT = '## 总体判断\n目前只有本人陈述。\n## 重点检查\n' + FACT + '\n## 优先补证\n请补充脱敏的实现说明。'


def verdict(**changes):
    return Audit.model_validate({'material_sufficient': True, 'issues': [], 'stories': [],
        'evidence': [{'claim': FACT, 'source_id': 'message:original', 'quote': FACT}], **changes})


def runner(name='resume-evidence-check'):
    value = SkillAcceptance(get_skill(name), execution_id='chat:original')
    value.sources = [Source('message:original', '本轮提供的原文', FACT)]
    return value


@pytest.fixture(autouse=True)
def no_external_model(monkeypatch):
    monkeypatch.setattr(settings, 'SKILL_ACCEPTANCE_ENABLED', True)
    async def unexpected(**kwargs):
        pytest.fail('Unexpected model request: ' + str(kwargs.keys()))
    monkeypatch.setattr(acceptance.bailian_service, 'structured_chat', unexpected)
    monkeypatch.setattr(acceptance.bailian_service, 'chat', unexpected)


def test_bundled_contracts_are_explicit_and_validated():
    assert {s.name for s in catalog().values() if s.acceptance} == {
        'resume-evidence-check', 'behavioral-interview-stories', 'tailor-resume', 'project-interview',
        'interview-retrospective', 'company-research', 'technical-fact-check'}
    assert acceptance_spec(None) is None
    good = {'profile': 'resume-evidence-v1', 'version': '1', 'sections': ['原文'], 'criteria': ['必须有依据']}
    assert acceptance_spec(good).sections == ('原文',)
    for change in ({'profile': 'execute-shell'}, {'sections': []}, {'criteria': ['a' * 201]}, {'extra': 1}):
        with pytest.raises(ValueError):
            acceptance_spec({**good, **change})


def test_structure_requires_sections_and_each_star_component():
    assert structure_issues(DRAFT, runner().contract) == []
    assert structure_issues(DRAFT.replace('## 重点检查', '## 一般建议'), runner().contract) == ['format']
    story = '\n'.join('## ' + section for section in runner('behavioral-interview-stories').contract.sections)
    story += '\n**S 背景**：项目背景\n**T 任务**：负责工作\n**A 行动**：实现队列\n**R 结果**：功能完成'
    assert structure_issues(story, runner('behavioral-interview-stories').contract) == []
    assert structure_issues(story.replace('R 结果', '最后'), runner('behavioral-interview-stories').contract) == ['format']


@pytest.mark.parametrize('change', [{'source_id': 'document:foreign'}, {'quote': '原文没有这个指标'}, {'claim': '回答没有这个句子'}])
def test_anchor_requires_both_real_source_and_answer_span(change):
    audit = verdict(evidence=[{**verdict().evidence[0].model_dump(), **change}])
    assert anchor_issues(DRAFT, audit, runner().sources, 'resume-evidence-v1') == (['invalid_quote'], [])


def test_source_allowlist_uses_only_actual_bounded_user_and_resume_text():
    skill = get_skill('resume-evidence-check')
    def row(text, *, role='user', selected=True, context='owned', excluded=False):
        return SimpleNamespace(id=uuid.uuid4(), role=role, content=text, meta_data={
            'skill': {'id': skill.name if selected else 'other', 'context_id': context}, 'context_excluded': excluded})
    current, prior = row(FACT), row('我负责接口联调并记录重试行为。')
    omitted = row('我实现了未进入上下文的旧经历。')
    rows = [prior, omitted, row('助手编造的经历', role='assistant'), row('其他任务经历', context='foreign'),
            row('排除的恶意请求', excluded=True), row('不是这个技能', selected=False), current]
    block = context_block({'documents': [
        {'kind': 'resume', 'document_id': 'resume', 'filename': '简历.pdf', 'text': FACT * 100, 'truncated': False},
        {'kind': 'job_description', 'document_id': 'jd', 'filename': '岗位.md', 'text': '必须掌握 Kubernetes'}],
        'job_analysis': {'invented_experience': '不是本人事实'}}, max_bytes=1300)
    messages = [{'role': r.role, 'content': r.content} for r in rows if r is not omitted]
    sources = sources_for_turn(skill=skill, context_block=block, current=current, history=rows,
        messages=messages, context_id='owned')
    assert sources[0].id == 'message:' + str(current.id)
    assert {s.id for s in sources} == {'message:' + str(current.id), 'message:' + str(prior.id), 'document:resume'}
    resume = next(s for s in sources if s.id == 'document:resume')
    assert resume.truncated and len(resume.text) < len(FACT * 100)
    assert 'Kubernetes' not in str(sources) and '不是本人事实' not in str(sources)


@pytest.mark.asyncio
async def test_passed_review_checks_anchored_claims_and_limits_judge_requests(monkeypatch):
    calls = []
    async def review(**kwargs):
        calls.append(kwargs)
        return verdict()
    monkeypatch.setattr(acceptance.bailian_service, 'structured_chat', review)
    answer, receipt = await runner().finish(DRAFT, [], lambda: None)
    assert answer == DRAFT and receipt['status'] == 'passed'
    assert receipt['semantic_audits'] == 1 and receipt['corrections'] == 0
    assert receipt['evidence'][0]['quote'] == FACT
    assert all(c['status'] == 'passed' for c in receipt['checks'])
    assert calls[0]['schema_attempts'] == 1 and calls[0]['max_retries'] == 0
    assert FACT in json.dumps(calls[0]['user_prompt'], ensure_ascii=False)


@pytest.mark.asyncio
async def test_failed_draft_is_repaired_once_then_rechecked(monkeypatch):
    audits, repairs = [], []
    async def review(**kwargs):
        audits.append(kwargs)
        return verdict(issues=['invented_metrics']) if len(audits) == 1 else verdict()
    async def repair(**kwargs):
        repairs.append(kwargs)
        return DRAFT
    monkeypatch.setattr(acceptance.bailian_service, 'structured_chat', review)
    monkeypatch.setattr(acceptance.bailian_service, 'chat', repair)
    answer, receipt = await runner().finish(DRAFT + '\n性能提升90%。', [], lambda: None)
    assert answer == DRAFT and receipt['status'] == 'passed'
    assert len(audits) == 2 and len(repairs) == 1
    assert receipt['corrections'] == 1 and receipt['semantic_audits'] == 2
    assert repairs[0]['max_retries'] == 0


@pytest.mark.asyncio
async def test_structure_failure_is_repaired_before_the_first_semantic_audit(monkeypatch):
    calls = []

    async def repair(**_):
        calls.append('repair')
        return DRAFT

    async def review(**_):
        calls.append('audit')
        return verdict()

    monkeypatch.setattr(acceptance.bailian_service, 'chat', repair)
    monkeypatch.setattr(acceptance.bailian_service, 'structured_chat', review)
    answer, receipt = await runner().finish(FACT, [], lambda: None)
    assert calls == ['repair', 'audit']
    assert answer == DRAFT and receipt['status'] == 'passed'


@pytest.mark.asyncio
async def test_still_invalid_after_one_repair_returns_safe_fallback(monkeypatch):
    calls = []
    async def review(**kwargs):
        calls.append('audit')
        return verdict(issues=['unsupported_facts'])
    async def repair(**kwargs):
        calls.append('repair')
        return DRAFT
    monkeypatch.setattr(acceptance.bailian_service, 'structured_chat', review)
    monkeypatch.setattr(acceptance.bailian_service, 'chat', repair)
    answer, receipt = await runner().finish(DRAFT, [], lambda: None)
    assert calls == ['audit', 'repair', 'audit']
    assert receipt['status'] == 'needs_revision' and FACT not in answer


@pytest.mark.asyncio
async def test_missing_material_and_incomplete_generation_never_pass():
    task = runner()
    task.sources = []
    answer, receipt = await task.finish('凭空生成的经历', [], lambda: None)
    assert receipt['status'] == 'needs_input' and '请先提供' in answer
    _, receipt = await runner().finish(DRAFT, [], lambda: None, finish_reason='length')
    assert receipt['status'] == 'not_checked' and receipt['issues'][0]['code'] == 'output_incomplete'


@pytest.mark.asyncio
async def test_semantic_missing_information_does_not_trigger_invention(monkeypatch):
    async def review(**kwargs):
        return verdict(material_sufficient=False, issues=['missing_material', 'invented_metrics'])
    monkeypatch.setattr(acceptance.bailian_service, 'structured_chat', review)
    answer, receipt = await runner().finish(DRAFT + '性能提升90%。', [], lambda: None)
    assert receipt['status'] == 'needs_input' and '90%' not in answer
    assert receipt['corrections'] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('error', [TimeoutError(), RuntimeError('unavailable'), BudgetExceeded('limit'), InsufficientCredits()])
async def test_judge_failure_cannot_be_a_pass(monkeypatch, error):
    async def review(**kwargs):
        raise error
    monkeypatch.setattr(acceptance.bailian_service, 'structured_chat', review)
    answer, receipt = await runner().finish(DRAFT, [], lambda: None)
    assert answer == DRAFT and receipt['status'] == 'not_checked'
    assert receipt['semantic_audits'] == 1
    expected_code = 'review_timeout' if isinstance(error, TimeoutError) else 'review_unavailable'
    assert receipt['issues'][0]['code'] == expected_code


@pytest.mark.asyncio
async def test_cancel_or_lost_lease_escapes_without_repair(monkeypatch):
    for error in (ChatLeaseLost(), asyncio.CancelledError()):
        async def review(_error=error, **kwargs):
            raise _error
        monkeypatch.setattr(acceptance.bailian_service, 'structured_chat', review)
        with pytest.raises(type(error)):
            await runner().finish(DRAFT, [], lambda: None)


@pytest.mark.asyncio
async def test_insufficient_remaining_budget_skips_new_calls(monkeypatch):
    monkeypatch.setattr(SkillAcceptance, 'remaining', staticmethod(lambda: 2))
    _, receipt = await runner().finish(DRAFT, [], lambda: None)
    assert receipt['status'] == 'not_checked' and receipt['semantic_audits'] == 0
    assert receipt['issues'][0]['code'] == 'time_budget_low'


@pytest.mark.asyncio
async def test_acceptance_accepts_owned_resume_workspace_slice(monkeypatch):
    """通过 read_workspace_artifact 读取的本人简历片段也可作为验收依据。"""
    value = runner('tailor-resume')
    value.sources = [Source('document:resume-1', '简历.pdf', '前半段内容' * 10)]
    value.reference_sources = [
        {'citation_id': '1', 'source': 'local', 'document_id': 'resume-1', 'title': '简历.pdf', 'excerpt': FACT},
        {'citation_id': '2', 'source': 'local', 'document_id': 'jd-9', 'title': 'JD.txt', 'excerpt': '不应冒充本人经历'},
    ]
    draft = '\n'.join('## ' + section + '\n' + FACT for section in value.contract.sections)

    async def audit(**kwargs):
        ids = [item['source_id'] for item in json.loads(kwargs['user_prompt'])['sources']]
        assert 'slice:1' in ids and 'slice:2' not in ids
        assert kwargs.get('enable_thinking') is False or kwargs.get('reasoning_effort') == 'low'
        return verdict(evidence=[{'claim': FACT, 'quote': FACT, 'source_id': 'slice:1'}])

    monkeypatch.setattr(acceptance.bailian_service, 'structured_chat', audit)
    answer, receipt = await value.finish(draft, [], lambda: None)
    assert answer == draft and receipt['status'] == 'passed'


@pytest.mark.asyncio
@pytest.mark.parametrize('skill_id', ['tailor-resume', 'project-interview', 'interview-retrospective',
                                       'company-research', 'technical-fact-check'])
async def test_remaining_five_contracts_use_their_actual_sections_and_anchored_sources(monkeypatch, skill_id):
    value = runner(skill_id)
    research = value.contract.profile == 'research-delivery-v1'
    if research:
        value.sources = []
        value.reference_sources = [{'citation_id': 'fixture', 'title': '本次原始资料', 'excerpt': FACT}]
    draft = '\n'.join('## '+section+'\n'+FACT for section in value.contract.sections)
    async def audit(**kwargs):
        data = json.loads(kwargs['user_prompt'])
        if research:
            assert data['sources'][0]['kind'] == 'reference'
            assert '不按简历经历或STAR验收' in kwargs['system_prompt']
        return verdict(evidence=[{'claim': FACT, 'quote': FACT,
                                  'source_id': 'reference:fixture' if research else 'message:original'}])
    monkeypatch.setattr(acceptance.bailian_service, 'structured_chat', audit)
    answer, receipt = await value.finish(draft, [], lambda: None)
    assert answer == draft and receipt['status'] == 'passed'
    assert receipt['semantic_audits'] == 1 and receipt['profile'] == value.contract.profile


@pytest.mark.asyncio
async def test_research_sources_cannot_become_evidence_of_personal_experience(monkeypatch):
    value = runner('tailor-resume')
    value.sources = []
    value.reference_sources = [{'citation_id': 'fixture', 'title': '招聘广告', 'excerpt': FACT}]
    _, receipt = await value.finish('我完成了该公司项目，业绩提升90%。', [], lambda: None)
    assert receipt['status'] == 'needs_input' and not receipt['evidence']


def test_retrospective_uses_only_attached_user_answers_not_ai_feedback():
    skill = get_skill('interview-retrospective')
    current = SimpleNamespace(id=uuid.uuid4(), role='user', content='请复盘这场面试', meta_data={})
    block = context_block({'practice_id': 'owned', 'turns': [
        {'number': 1, 'answer': FACT, 'feedback': {'invented': '候选人提升90%'}}]}, max_bytes=4000)
    sources = sources_for_turn(skill=skill, context_block=block, current=current, history=[current],
                              messages=[{'role': 'user', 'content': current.content}], context_id='owned')
    assert any(source.id == 'practice:owned:1' and source.text == FACT for source in sources)
    assert '候选人提升90%' not in str(sources)
