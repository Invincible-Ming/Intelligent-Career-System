"""Conservative task matching after the existing safety/intent decision.

No additional LLM call, automatic network permission or implicit file selection.
Ambiguous requests stay in ordinary chat so the assistant can clarify them.
"""
import re
import unicodedata

from app.skills.registry import get_skill

_RULES = {
    'tailor-resume': r'(?:优化|修改|润色|改写|完善|调整).{0,16}(?:简历|履历)|(?:简历|履历).{0,20}(?:优化|修改|润色|改写|完善|调整)',
    'project-interview': r'项目(?![^。！？\n]{0,12}经得起).{0,12}(?:深挖|追问|模拟面试)|(?:深挖|追问).{0,12}项目|(?:围绕|针对|根据).{0,12}项目.{0,16}(?:面试|出题)',
    'interview-retrospective': r'复盘.{0,14}(?:面试|回答)|(?:面试|回答).{0,14}复盘|(?:面试|回答).{0,12}(?:弱项|补强)',
    'company-research': r'(?:调研|调查|了解|查一下|查查).{0,25}(?:公司|企业|[^\s，。！？]{1,8}(?:科技|集团|有限|股份)|字节(?:跳动)?|阿里(?:巴巴)?|腾讯|华为|百度|美团|滴滴|京东|拼多多|小米|快手|抖音|网易|新浪|搜狐|携程|爱奇艺|bilibili|b站)|(?:公司|企业).{0,20}(?:调研|调查)',
    'technical-fact-check': r'(?:核查|核实|检查|确认).{0,22}(?:技术|技术表述|项目讲解|说法|原理)|(?:技术表述|项目讲解|这[个种段]说法).{0,16}(?:准确|正确|对不对|有误)',
    'resume-evidence-check': r'简历经历证据检查|(?:检查|核查|核对|审查).{0,16}(?:简历|经历).{0,18}(?:证据|依据|夸大|真实性|支撑)|(?:简历|项目经历).{0,18}(?:经得起.{0,6}追问|有没有.{0,6}(?:证据|依据)|是否.{0,6}夸大)|(?:证据检查|真实性检查).{0,10}(?:简历|经历)',
    'behavioral-interview-stories': r'(?:整理|梳理|准备|打磨|组织).{0,20}(?:行为面试|面试故事|star\s*故事)|行为面试.{0,12}(?:故事|素材|经历|回答)',
    'learning-sprint-coach': r'(?:制定|拆解|安排|规划|生成).{0,16}(?:学习冲刺|学习计划|补强计划|复习计划|学习路径|周计划)|(?:短板|缺口|薄弱项).{0,12}(?:怎么学|学习计划|冲刺计划|补强路径)|学习冲刺教练',
    'system-design-drill': r'(?:系统设计|架构设计|高并发设计).{0,14}(?:演练|训练|模拟|练习|出题|追问)|(?:演练|模拟|练习).{0,14}(?:系统设计|架构设计|高并发场景)|场景设计.{0,10}(?:演练|面试)|系统设计与场景演练',
    'career-strategy-diagnosis': r'求职策略.{0,12}(?:诊断|评估|调整|分析)|投递.{0,12}(?:已读不回|没回应|卡点|排查|诊断)|(?:校招|社招|转岗|转行).{0,14}(?:策略诊断|打法对比|路线选择)|求职.{0,10}(?:卡点诊断|定位诊断)',
}
_NEGATED = re.compile(r'(?:不要|不用|不必|无需|别|不需要)\s*(?:帮我|再|去)?\s*(?:做)?\s*$')
_CONTINUE = re.compile(r'^(?:请)?(?:继续|接着说|展开一下|再详细(?:说说?|说?一下|一点)|按这个(?:修改|来)|优化一下|就最近一次|最近一次|上[一]?次|把.{1,20}改.{1,10})[。.!！\s]*$')


def match_skill(message, analysis):
    if not analysis.allow_tools:
        return None
    text = unicodedata.normalize('NFKC', message).casefold()
    if re.match(r'^(?:请)?(?:什么是|解释一下|介绍一下)', text):
        return None
    matches = []
    for name, pattern in _RULES.items():
        for found in re.finditer(pattern, text):
            if not _NEGATED.search(text[max(0, found.start() - 12):found.start()]):
                matches.append(name)
                break
    return get_skill(matches[0]) if len(matches) == 1 else None


def asks_for_latest_interview(message):
    return bool(re.search(r'(?:最近|最新|上[一]?次).{0,10}(?:面试|回答)|(?:面试|回答).{0,10}(?:最近|最新|上[一]?次)', message)
                or message.strip().rstrip('。.!！') in ('就最近一次', '最近一次', '上次', '上一次'))


def continued_skill(message, history):
    if not _CONTINUE.fullmatch(message.strip()):
        return None
    previous = next((row for row in reversed(history) if row.role == 'user'), None)
    skill = (previous.meta_data or {}).get('skill') if previous else None
    return skill if skill and skill.get('applied') else None
