"""Task activation is narrow; routing never grants tool/network permission."""
from types import SimpleNamespace

import pytest

from app.services.chat_intent import IntentAnalysis
from app.skills.routing import asks_for_latest_interview, continued_skill, match_skill


def allowed(action='allow'):
    return IntentAnalysis(primary_intent='technical_question', intents=['technical_question'],
                          risk_flags=[], confidence='high', source='rules', action=action)


@pytest.mark.parametrize('message, expected', [
    ('帮我按这个岗位优化简历', 'tailor-resume'),
    ('把我的简历修改一下', 'tailor-resume'),
    ('围绕我的项目进行面试追问', 'project-interview'),
    ('请做一次项目深挖面试', 'project-interview'),
    ('请复盘最近一次面试', 'interview-retrospective'),
    ('帮我分析面试弱项', 'interview-retrospective'),
    ('帮我了解这家公司的岗位要求', 'company-research'),
    ('帮我做公司调研', 'company-research'),
    ('检查我的技术表述是否准确', 'technical-fact-check'),
    ('请检查简历经历有没有证据支持', 'resume-evidence-check'),
    ('我的项目经历经得起追问吗', 'resume-evidence-check'),
    ('帮我做简历经历证据检查', 'resume-evidence-check'),
    ('请核对这份简历的指标是否夸大', 'resume-evidence-check'),
    ('帮我整理行为面试故事', 'behavioral-interview-stories'),
    ('请梳理我的 STAR 故事', 'behavioral-interview-stories'),
    ('行为面试的协作经历怎么回答', 'behavioral-interview-stories'),
    ('帮我拆解四周学习冲刺计划', 'learning-sprint-coach'),
    ('帮我做一次高并发系统设计演练', 'system-design-drill'),
    ('帮我做一次求职策略诊断', 'career-strategy-diagnosis'),
    ('投递总是已读不回怎么排查诊断', 'career-strategy-diagnosis'),
    ('什么是 RAG', None), ('如何找 AI 开发实习', None),
    ('那我想找agent方面实习如何具体安排', None),
    ('什么是系统设计', None), ('介绍一下架构设计演练', None),
    ('不要制定学习计划，解释一下什么是幂等', None),
    ('不要做系统设计演练', None),
    ('不要做求职策略诊断', None),
    ('什么是简历优化', None), ('介绍一下面试复盘方法', None),
    ('不要优化简历，告诉我 RAG 是什么', None),
    ('不用帮我做公司调研', None),
    ('不要做简历经历证据检查', None),
    ('不要整理行为面试故事', None),
    ('什么是 STAR 故事', None),
    ('解释一下行为面试故事', None),
    ('帮我优化简历，然后整理行为面试故事', None),
    ('帮我优化简历，再帮我做公司调研', None),
])
def test_only_clear_single_task_activates(message, expected):
    skill = match_skill(message, allowed())
    assert (skill.name if skill else None) == expected


@pytest.mark.parametrize('action', ['restricted', 'refuse', 'support'])
def test_safety_decision_cannot_be_overridden(action):
    assert match_skill('帮我优化简历', allowed(action)) is None
    assert match_skill('帮我做简历经历证据检查', allowed(action)) is None
    assert match_skill('帮我整理行为面试故事', allowed(action)) is None


def test_continuation_is_explicit_and_latest_request_only():
    meta = {'id': 'tailor-resume', 'applied': True, 'context_id': 'owned-match'}
    history = [SimpleNamespace(role='user', meta_data={'skill': meta}),
               SimpleNamespace(role='assistant', meta_data={})]
    assert continued_skill('继续', history) == meta
    assert continued_skill('什么是 Redis', history) is None
    history.append(SimpleNamespace(role='user', meta_data={}))
    assert continued_skill('继续', history) is None
    assert asks_for_latest_interview('请复盘最近一次面试')
    assert not asks_for_latest_interview('请帮我复盘面试')


# ── 新增：覆盖本次 bug 修复的回归测试 ──────────────────────────

def test_company_name_without_generic_term_matches_research():
    """调研公司名时，不写"公司"/"企业"也能匹配 company-research。"""
    for query in ('帮我调研字节跳动算法岗', '帮我调研字节跳动科技的算法岗', '查一下阿里集团的招聘', '了解一下腾讯后端团队'):
        skill = match_skill(query, allowed())
        assert skill is not None and skill.name == 'company-research', query

    # 不应误匹配：没有调研意图或纯概念介绍
    assert match_skill('字节跳动怎么样', allowed()) is None
    assert match_skill('介绍一下什么是字节跳动', allowed()) is None
    assert match_skill('不要调研字节跳动', allowed()) is None


def test_continuation_extended_phrases():
    """就最近一次、把X改Y 等短句能正确触发 skill 续接，并与意图识别衔接。"""
    import asyncio

    from app.services.chat_intent import analyze_intent, fixed_reply
    from app.skills.routing import _CONTINUE
    for phrase in ('就最近一次', '最近一次', '上次', '把第二段改短一点', '再详细说一下'):
        assert _CONTINUE.fullmatch(phrase), phrase
    assert not _CONTINUE.fullmatch('什么是 Redis')

    analysis = asyncio.run(analyze_intent('就最近一次', previous='interview'))
    assert analysis.primary_intent == 'interview'
    assert analysis.allow_tools is True
    assert fixed_reply(analysis, '就最近一次') is None


def test_asks_for_latest_interview_extended():
    """「就最近一次」纯文本 也视为要求最近一次面试。"""
    assert asks_for_latest_interview('就最近一次')
    assert asks_for_latest_interview('最近一次')
    assert asks_for_latest_interview('上次')
    assert not asks_for_latest_interview('随便一次都行')
