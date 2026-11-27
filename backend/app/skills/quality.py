"""Calibrate the original skill draft, without repairing it or inventing human labels."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.config import settings
from app.core.limits import BudgetExceeded, InvocationBudget, invocation_budget
from app.services.credits import InsufficientCredits
from app.services.execution_manifest import capture_manifest, fingerprint
from app.skills.acceptance import SkillAcceptance
from app.skills.contracts import Source, anchor_issues, has_material, structure_issues
from app.skills.registry import get_skill

Decision = Literal['passed', 'needs_revision', 'needs_input', 'not_checked']
GoldDecision = Literal['passed', 'needs_revision', 'needs_input']


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid')


class CaseSource(Strict):
    id: str = Field(min_length=1, max_length=100)
    text: str = Field(min_length=1, max_length=7000)
    kind: Literal['user_statement', 'reference'] = 'user_statement'


class QualityCase(Strict):
    id: str = Field(pattern=r'^[a-z0-9-]{1,80}$')
    skill_id: str
    draft: str = Field(min_length=1, max_length=16000)
    sources: list[CaseSource] = Field(max_length=12)
    suggested_label: GoldDecision
    rationale: str = Field(max_length=600)

    @model_validator(mode='after')
    def valid_skill(self):
        selected = get_skill(self.skill_id)
        if selected is None or selected.acceptance is None:
            raise ValueError('skill has no acceptance contract')
        if len({s.id for s in self.sources}) != len(self.sources) or sum(len(s.text) for s in self.sources) > 10000:
            raise ValueError('ambiguous or oversized sources')
        return self


class QualityDataset(Strict):
    version: Literal[1]
    name: str
    provenance: Literal['synthetic_development_unreviewed']
    cases: list[QualityCase] = Field(min_length=1, max_length=200)

    @model_validator(mode='after')
    def unique(self):
        if len({c.id for c in self.cases}) != len(self.cases):
            raise ValueError('duplicate case id')
        return self


class Annotation(Strict):
    case_id: str
    case_sha256: str
    reviewed: bool = Field(default=False, strict=True)
    expected: GoldDecision | None = None
    reviewer: str = Field(default='', max_length=100)
    reviewed_at: datetime | None = None
    note: str = Field(default='', max_length=1000)

    @model_validator(mode='after')
    def reviewed_label(self):
        if self.reviewed and (self.expected is None or not self.reviewer.strip()
                or self.reviewed_at is None or self.reviewed_at.utcoffset() is None):
            raise ValueError('reviewed labels need a reviewer, timezone-aware date and expected decision')
        return self


class Prediction(Strict):
    case_id: str
    case_sha256: str
    status: Decision
    issues: list[str] = Field(default_factory=list, max_length=12)


def case_hash(case):
    skill = get_skill(case.skill_id)
    return fingerprint({'case': case.model_dump(mode='json'), 'skill_version': skill.version,
        'instructions': fingerprint(skill.instructions), 'contract': skill.acceptance.summary()})


def annotation_template(dataset):
    return [Annotation(case_id=case.id, case_sha256=case_hash(case)).model_dump(mode='json') for case in dataset.cases]


def score(dataset, predictions, annotations, *, include_groups=True):
    cases = {case.id: case for case in dataset.cases}
    def bound(items):
        result = {}
        for item in items:
            if item.case_id in result or item.case_id not in cases:
                raise ValueError('unknown or duplicate case id')
            if item.case_sha256 != case_hash(cases[item.case_id]):
                raise ValueError('case text changed; old labels or predictions cannot be reused')
            result[item.case_id] = item
        return result
    predicted, labels = bound(predictions), bound(annotations)
    counts = {'tp': 0, 'fp': 0, 'tn': 0, 'fn': 0, 'reviewed': 0, 'decided': 0, 'exact': 0}
    rows = []
    for identifier, case in cases.items():
        label, prediction = labels.get(identifier), predicted.get(identifier)
        reviewed = bool(label and label.reviewed)
        rows.append({'case_id': identifier, 'skill_id': case.skill_id, 'reviewed': reviewed,
            'expected': label.expected if reviewed else None, 'predicted': prediction.status if prediction else None})
        if not reviewed:
            continue
        counts['reviewed'] += 1
        if prediction is None or prediction.status == 'not_checked':
            continue
        counts['decided'] += 1
        positive, expected = prediction.status == 'passed', label.expected == 'passed'
        counts['tp' if positive and expected else 'fp' if positive else 'fn' if expected else 'tn'] += 1
        counts['exact'] += prediction.status == label.expected
    def ratio(numerator, denominator):
        return numerator / denominator if denominator else None
    result = {'dataset_sha256': fingerprint(dataset.model_dump(mode='json')), 'case_count': len(cases),
        'label_origin': 'user_supplied_review_records' if counts['reviewed'] else 'no_reviewed_labels',
        'counts': counts, 'reviewed_coverage': counts['reviewed'] / len(cases),
        'decision_coverage': ratio(counts['decided'], counts['reviewed']),
        'false_accept_rate': ratio(counts['fp'], counts['fp'] + counts['tn']),
        'false_reject_rate': ratio(counts['fn'], counts['fn'] + counts['tp']),
        'exact_status_accuracy': ratio(counts['exact'], counts['decided']), 'cases': rows,
        'scope': '只评价原始草稿，不先修正后评分。未核对或缺少预测属于弃权，不算正确拒绝；合成建议标签不作为人工金标。'}
    if include_groups:
        result['by_skill'] = {}
        for skill in sorted({case.skill_id for case in dataset.cases}):
            subset = [case for case in dataset.cases if case.skill_id == skill]
            ids = {case.id for case in subset}
            values = score(dataset.model_copy(update={'cases': subset}),
                [p for key, p in predicted.items() if key in ids],
                [label for key, label in labels.items() if key in ids], include_groups=False)
            result['by_skill'][skill] = {k: values[k] for k in ('counts', 'decision_coverage',
                'false_accept_rate', 'false_reject_rate', 'exact_status_accuracy')}
    return result


async def judge_draft(case):
    skill = get_skill(case.skill_id)
    checker = SkillAcceptance(skill, execution_id='benchmark:' + case.id)
    checker.sources = [Source(s.id, '基准资料', s.text, False, s.kind) for s in case.sources]
    research = skill.acceptance.profile == 'research-delivery-v1'
    if not research:
        checker.sources = [source for source in checker.sources if source.kind != 'reference']
    material = (any(s.kind == 'reference' or len(s.text) >= 60 for s in checker.sources)
                if research else has_material(checker.sources))
    issues = structure_issues(case.draft, skill.acceptance)
    status = 'needs_input' if not material else 'needs_revision' if issues else 'not_checked'
    if not material:
        issues = ['missing_material']
    if material and not issues:
        token = invocation_budget.set(InvocationBudget(time.monotonic()+settings.SKILL_ACCEPTANCE_TIMEOUT+1,
            max_calls=1, model_timeout=settings.SKILL_ACCEPTANCE_TIMEOUT))
        try:
            async with asyncio.timeout(settings.SKILL_ACCEPTANCE_TIMEOUT+1):
                audit = await checker.review(case.draft, lambda: None)
            anchors, _ = anchor_issues(case.draft, audit, checker.sources, skill.acceptance.profile)
            issues = list(dict.fromkeys([*anchors, *audit.issues]))
            if not audit.material_sufficient:
                status, issues = 'needs_input', list(dict.fromkeys(['missing_material', *issues]))
            else:
                status = 'needs_revision' if issues else 'passed'
        except (Exception, BudgetExceeded, InsufficientCredits):
            status, issues = 'not_checked', ['review_unavailable']
        finally:
            invocation_budget.reset(token)
    return Prediction(case_id=case.id, case_sha256=case_hash(case), status=status, issues=issues)


def benchmark_manifest(dataset):
    from pathlib import Path
    return {'dataset_sha256': fingerprint(dataset.model_dump(mode='json')), 'runtime': capture_manifest('chat'),
        'calibration_code_sha256': fingerprint(Path(__file__).read_text()),
        'skills': {name: {'version': get_skill(name).version, 'contract': get_skill(name).acceptance.summary()}
                   for name in sorted({case.skill_id for case in dataset.cases})}}
