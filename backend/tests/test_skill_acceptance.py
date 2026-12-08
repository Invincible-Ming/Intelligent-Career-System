"""Acceptance checks use deterministic fixtures, never real model/API credits."""
import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.core.limits import BudgetExceeded
from app.services.bailian import ModelServiceError
from app.services.chat_lease import ChatLeaseLost
from app.services.credits import InsufficientCredits
from app.skills import acceptance as acceptance
from app.skills.acceptance import Audit, SkillAcceptance, Source, anchor_issues, sources_for_turn, structure_issues
from app.skills.context import context_block
from app.skills.registry import acceptance_spec, catalog, get_skill
from app.skills.resume_evidence import ResumeAudit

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
        'interview-retrospective', 'company-research', 'technical-fact-check',
        'learning-sprint-coach', 'system-design-drill', 'career-strategy-diagnosis'}
    assert acceptance_spec(None) is None
    for profile in ('resume-evidence-v1', 'coaching-delivery-v1'):
        good = {'profile': profile, 'version': '1', 'sections': ['原文'], 'criteria': ['必须有依据']}
        assert acceptance_spec(good).sections == ('原文',)
    for change in ({'profile': 'execute-shell'}, {'sections': []}, {'criteria': ['a' * 201]}, {'extra': 1},
                   {'section_aliases': {'其他章节': ['别名']}}):
        with pytest.raises(ValueError):
            acceptance_spec({**{'profile': 'resume-evidence-v1', 'version': '1', 'sections': ['原文'], 'criteria': ['必须有依据']}, **change})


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
@pytest.mark.parametrize(('evidence', 'diagnostic'), [
    ([], '核对模型没有选择可校验的简历段落'),
    ([{'resume_id': 'R999', 'answer_id': 'A1'}], '简历段落编号不在本轮材料中'),
    ([{'resume_id': 'R1', 'answer_id': 'A999'}], '回答段落编号不在本轮初稿中'),
])
async def test_resume_tailoring_retains_draft_when_only_quotes_fail(monkeypatch, evidence, diagnostic):
    task = runner('tailor-resume')
    draft = '\n\n'.join(f'## {section}\n{FACT}' for section in task.contract.sections)

    async def review(**_):
        return ResumeAudit(material_sufficient=True, issues=[], evidence=evidence)

    monkeypatch.setattr(acceptance.bailian_service, 'structured_chat', review)
    answer, receipt = await task.finish(draft, [], lambda: None)
    assert answer == draft
    assert receipt['status'] == 'needs_revision' and receipt['draft_retained']
    assert receipt['corrections'] == 0 and receipt['semantic_audits'] == 1
    assert [item['code'] for item in receipt['issues']] == ['invalid_quote']
    assert diagnostic in receipt['quote_diagnostics'][0]


@pytest.mark.asyncio
async def test_quote_only_recovery_does_not_override_semantic_issues(monkeypatch):
    async def review(**_):
        return ResumeAudit(material_sufficient=True, evidence=[], issues=['invented_metrics'])

    calls = []

    async def repair(**_):
        calls.append('repair')
        return draft

    task = runner('tailor-resume')
    draft = '\n\n'.join(f'## {section}\n性能提升90%。' for section in task.contract.sections)
    monkeypatch.setattr(acceptance.bailian_service, 'structured_chat', review)
    monkeypatch.setattr(acceptance.bailian_service, 'chat', repair)
    answer, receipt = await task.finish(draft, [], lambda: None)
    assert calls == ['repair']
    assert '90%' not in answer and receipt['status'] == 'needs_revision'
    assert not receipt.get('draft_retained')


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
async def test_learning_sprint_aligns_existing_sections_before_the_semantic_audit(monkeypatch):
    task = runner('learning-sprint-coach')
    draft = (
        '## 一、能力缺口与冲刺目标\n' + FACT
        + '\n\n**本周任务清单**\n任务：\n实现一个可运行的检索验收脚本。'
        + '\n\n知识精读与练习对应：\n核对 RRF 排序依据 [1]。'
        + '\n\n## 自测和验收标准\n同一批问题独立复跑两轮。'
    )
    expected = (draft.replace('## 一、能力缺口与冲刺目标', '## 能力差距与冲刺目标')
                .replace('**本周任务清单**', '## 本周期任务清单')
                .replace('知识精读与练习对应：', '## 知识精读与练习映射')
                .replace('## 自测和验收标准', '## 自测与验收标准'))

    async def review(**kwargs):
        assert json.loads(kwargs['user_prompt'])['answer'] == expected
        return verdict()

    monkeypatch.setattr(acceptance.bailian_service, 'structured_chat', review)
    answer, receipt = await task.finish(draft, [], lambda: None)
    assert answer == expected and receipt['status'] == 'passed'
    assert receipt['headings_aligned'] is True
    assert receipt['corrections'] == 0 and receipt['semantic_audits'] == 1


@pytest.mark.asyncio
async def test_unmatched_or_ambiguous_sections_keep_draft_without_any_model_calls():
    task = runner('learning-sprint-coach')
    draft = (
        '## 能力差距与冲刺目标\n' + FACT
        + '\n\n## 本周任务清单\n准备实验 A。'
        + '\n\n## 本周冲刺任务\n准备实验 B。'
        + '\n\n~~~markdown\n## 知识精读与练习映射\n示例文字。\n~~~'
        + '\n\n**自测验收标准**\n'
    )
    answer, receipt = await task.finish(draft, [], lambda: None)
    assert answer == draft
    assert receipt['status'] == 'needs_revision' and receipt['draft_retained']
    assert receipt['missing_sections'] == ['本周期任务清单', '知识精读与练习映射', '自测与验收标准']
    assert receipt['corrections'] == receipt['semantic_audits'] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('error', [TimeoutError(), ModelServiceError('request_timeout', 504)])
async def test_semantic_repair_timeout_preserves_draft_and_explains_failure(monkeypatch, error):
    async def review(**_):
        return verdict(issues=['invented_metrics'])

    async def repair(**_):
        raise error

    monkeypatch.setattr(acceptance.bailian_service, 'structured_chat', review)
    monkeypatch.setattr(acceptance.bailian_service, 'chat', repair)
    draft = DRAFT + '\n性能提升90%。'
    answer, receipt = await runner().finish(draft, [], lambda: None)
    assert answer == draft
    assert receipt['status'] == 'needs_revision' and receipt['draft_retained']
    assert [issue['code'] for issue in receipt['issues']] == ['invented_metrics', 'correction_timeout']
    assert receipt['corrections'] == 0 and receipt['semantic_audits'] == 1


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
        {'citation_id': '1', 'source': 'local', 'document_id': 'resume-1', 'title': '简历.pdf',
         'excerpt': FACT + '\n...\n实现文档处理任务的异步回调。'},
        {'citation_id': '2', 'source': 'local', 'document_id': 'jd-9', 'title': 'JD.txt', 'excerpt': '不应冒充本人经历'},
    ]
    draft = '\n'.join('## ' + section + '\n' + FACT for section in value.contract.sections)

    async def audit(**kwargs):
        data = json.loads(kwargs['user_prompt'])
        passage = next(item for item in data['resume_paragraphs'] if item['text'] == FACT)
        assert '不应冒充本人经历' not in kwargs['user_prompt']
        assert kwargs.get('enable_thinking') is False or kwargs.get('reasoning_effort') == 'low'
        assert kwargs['response_model'] is ResumeAudit
        assert set(ResumeAudit.model_json_schema()['$defs']['ParagraphAnchor']['properties']) == {'answer_id', 'resume_id'}
        return ResumeAudit(material_sufficient=True, issues=[], evidence=[
            {'answer_id': 'A1', 'resume_id': passage['resume_id']},
        ])

    monkeypatch.setattr(acceptance.bailian_service, 'structured_chat', audit)
    answer, receipt = await value.finish(draft, [], lambda: None)
    assert answer == draft and receipt['status'] == 'passed'
    assert receipt['evidence'][0]['source_id'] == 'slice:1'
    assert receipt['evidence'][0]['quote'] == FACT
    assert receipt['evidence'][0]['paragraph_id'].startswith('R')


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
        if skill_id == 'tailor-resume':
            assert data['resume_paragraphs'][0]['text'] == FACT
            return ResumeAudit(material_sufficient=True, issues=[], evidence=[
                {'answer_id': 'A1', 'resume_id': 'R1'},
            ])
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


@pytest.mark.asyncio
async def test_career_delivery_judge_distinguishes_advice_and_placeholders(monkeypatch):
    value = runner('tailor-resume')
    value.sources = [Source('document:resume-1', '简历.pdf', FACT)]
    draft = '\n'.join('## ' + section + '\n' + FACT for section in value.contract.sections)
    captured = []

    async def audit(**kwargs):
        captured.append(kwargs['system_prompt'])
        return ResumeAudit(material_sufficient=True, issues=[], evidence=[{'answer_id': 'A1', 'resume_id': 'R1'}])

    monkeypatch.setattr(acceptance.bailian_service, 'structured_chat', audit)
    answer, receipt = await value.finish(draft, [], lambda: None)
    assert answer == draft and receipt['status'] == 'passed'
    assert '不得误判为 mixed_advice_fact' in captured[0]
    assert '不要因' not in captured[0] and '不得因为仍有待补项就把 material_sufficient 设为 false' in captured[0]


@pytest.mark.asyncio
async def test_coaching_delivery_accepts_mixed_plan_and_rag_sources_and_isolates_roles(monkeypatch):
    skill = get_skill('learning-sprint-coach')
    value = SkillAcceptance(skill, execution_id='chat:coaching')
    current = SimpleNamespace(id=uuid.uuid4(), role='user', content='帮我把本周冲刺拆细', meta_data={})
    block = context_block({
        'status': 'found',
        'learning_id': 'plan-1',
        'display_title': '后端研发 · 学习计划',
        'target_role': '后端研发',
        'available_weeks': 4,
        'hours_per_week': 10,
        'summary': '聚焦分布式可靠性与幂等设计',
        'items': [{'skill': '幂等设计', 'priority': 'high', 'estimated_days': 5, 'reason': '支付防重', 'tasks': ['写出并发防重测试']}],
        'weekly_plan': ['第 1 周：掌握超时重发幂等'],
    }, max_bytes=4000)
    value.sources = sources_for_turn(
        skill=skill,
        context_block=block,
        current=current,
        history=[current],
        messages=[{'role': 'user', 'content': current.content}],
        context_id='plan-1',
    )
    assert any(s.id == 'learning:plan-1' and s.kind == 'user_statement' for s in value.sources)

    value.reference_sources = [
        {'citation_id': 'wiki1', 'source': 'local', 'document_id': 'pub-doc-1', 'title': '105-幂等设计的思维模型.md', 'excerpt': '超时重发需客户端幂等键与数据库唯一约束配合。'},
    ]
    draft = (
        '## 能力差距与冲刺目标\n结合后端研发学习计划，本周聚焦幂等设计。\n'
        '## 本周期任务清单\n第 1 周完成超时重发与防重校验。\n'
        '## 知识精读与练习映射\n超时重发需客户端幂等键与数据库唯一约束配合。\n'
        '## 自测与验收标准\n写出并发重复提交通过测试的脚本。'
    )

    async def audit(**kwargs):
        data = json.loads(kwargs['user_prompt'])
        by_id = {s['source_id']: s['kind'] for s in data['sources']}
        assert by_id['learning:plan-1'] == 'user_statement'
        assert by_id['reference:wiki1'] == 'reference'
        return verdict(evidence=[
            {'claim': '超时重发需客户端幂等键与数据库唯一约束配合。', 'quote': '超时重发需客户端幂等键与数据库唯一约束配合。', 'source_id': 'reference:wiki1'},
        ])

    monkeypatch.setattr(acceptance.bailian_service, 'structured_chat', audit)
    answer, receipt = await value.finish(draft, [], lambda: None)
    assert answer == draft and receipt['status'] == 'passed'


def test_early_missing_material_handles_coaching_and_public_only_kb():
    from types import SimpleNamespace

    from app.services.chat_evidence import has_lookup_tools

    public_gateway = SimpleNamespace(public_knowledge_only=True)
    kb_tool = [SimpleNamespace(name='search_career_knowledge')]
    assert has_lookup_tools(kb_tool, public_gateway) is False
    assert has_lookup_tools(kb_tool, SimpleNamespace(public_knowledge_only=False)) is True

    coaching = SkillAcceptance(get_skill('system-design-drill'), execution_id='chat:drill')
    assert coaching.early_missing_material_reply(
        has_lookup_tools=False,
        reference_sources_count=0,
        selection='entry',
        skill_context_status=None,
        web_search=False,
        current_message='请出题演练搜索请求突增的限流与降级',
    ) is None
    short_empty = coaching.early_missing_material_reply(
        has_lookup_tools=False,
        reference_sources_count=0,
        selection='entry',
        skill_context_status=None,
        web_search=False,
        current_message='帮我',
    )
    assert short_empty is not None and short_empty[1]['status'] == 'needs_input'
