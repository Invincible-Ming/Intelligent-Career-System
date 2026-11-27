"""Deterministic delivery checks. Free-text user goals still need explicit final review."""
import re
import unicodedata

from pydantic import ValidationError

from app.core.schemas import InterviewPlan, LearningPlan


class DeliveryRejected(ValueError):
    pass


def validate_delivery(kind, result, request):
    try:
        return _validate_delivery(kind, result, request)
    except ValidationError:
        raise DeliveryRejected('交付结构未满足任务要求') from None


def _validate_delivery(kind, result, request):
    if kind == 'interview':
        plan = InterviewPlan.model_validate(result)
        questions = plan.questions
        expected = request.get('question_count')
        def normalize(value):
            return re.sub(r'\W+', '', unicodedata.normalize('NFKC', value)).casefold()
        if not questions or (expected and len(questions) != expected):
            raise DeliveryRejected('面试题库题数不满足本次要求')
        if len({normalize(q.question) for q in questions}) != len(questions):
            raise DeliveryRejected('面试题库存在重复问题')
    elif kind == 'learning':
        plan = LearningPlan.model_validate(result)
        if not plan.items or not plan.weekly_plan or len(plan.weekly_plan) > request.get('available_weeks', 24):
            raise DeliveryRejected('学习计划缺少可执行项目或周期超出本次要求')
    return {'version': 1, 'status': 'passed', 'kind': kind,
            'scope': '结构与任务参数校验；用户自由文本目标须结合交付内容确认。'}
