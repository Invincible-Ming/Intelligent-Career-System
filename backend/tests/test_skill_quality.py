"""Calibration accounting distinguishes reviewed gold, synthetic suggestions and abstention."""
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.skills.quality import (
    Annotation,
    Prediction,
    QualityDataset,
    annotation_template,
    case_hash,
    judge_draft,
    score,
)
from app.skills.registry import catalog


def dataset():
    return QualityDataset.model_validate_json((Path(__file__).parents[1]/'app/skills/benchmarks/development_v1.json').read_text())


def label(case, expected):
    return Annotation(case_id=case.id, case_sha256=case_hash(case), reviewed=True, expected=expected,
                      reviewer='fixture-reviewer', reviewed_at=datetime.now(UTC))


def prediction(case, status):
    return Prediction(case_id=case.id, case_sha256=case_hash(case), status=status)


def test_synthetic_cases_cover_all_skills_but_never_count_as_human_gold():
    cases = dataset()
    assert len(cases.cases) == 21 and {c.skill_id for c in cases.cases} == set(catalog())
    result = score(cases, [prediction(c,c.suggested_label) for c in cases.cases],
                   [Annotation.model_validate(row) for row in annotation_template(cases)])
    assert result['counts']['reviewed'] == 0 and result['false_accept_rate'] is None
    assert result['label_origin'] == 'no_reviewed_labels'


def test_false_accept_reject_and_abstention_are_computed_without_inflating_coverage():
    cases = dataset().model_copy(deep=True)
    cases.cases = cases.cases[:4]
    labels = [label(c, s) for c,s in zip(cases.cases, ['passed','needs_revision','needs_input','passed'], strict=False)]
    predictions = [prediction(c,s) for c,s in zip(cases.cases,['needs_revision','passed','not_checked','passed'], strict=False)]
    result = score(cases,predictions,labels)
    assert result['counts'] == {'tp':1,'fp':1,'tn':0,'fn':1,'reviewed':4,'decided':3,'exact':1}
    assert result['false_accept_rate'] == 1 and result['false_reject_rate'] == .5
    assert result['decision_coverage'] == .75


def test_old_labels_duplicate_predictions_and_missing_review_details_are_rejected():
    cases=dataset()
    first=cases.cases[0]
    with pytest.raises(ValueError):
        score(cases,[prediction(first,'passed')]*2,[])
    reviewed=label(first,'passed')
    first.draft += '\n新增了一段内容'
    with pytest.raises(ValueError):
        score(cases,[],[reviewed])
    with pytest.raises(ValueError):
        Annotation(case_id='fixture',case_sha256='a'*64,reviewed=True,expected='passed')


@pytest.mark.asyncio
async def test_missing_material_is_not_sent_to_paid_judge(monkeypatch):
    from app.skills.acceptance import SkillAcceptance
    async def unexpected(*args,**kwargs):
        pytest.fail('missing source should not call judge')
    monkeypatch.setattr(SkillAcceptance,'review',unexpected)
    case=next(c for c in dataset().cases if c.id.endswith('-missing'))
    result=await judge_draft(case)
    assert result.status=='needs_input'


def test_cli_filters_a_subset_and_keeps_the_original_judge_manifest(tmp_path):
    import json
    import subprocess
    import sys
    cases = dataset()
    first = cases.cases[0]
    labels = annotation_template(cases)
    labels[0] = label(first, 'passed').model_dump(mode='json')
    annotation_path, prediction_path, output = (tmp_path / name for name in ('labels.json', 'predictions.json', 'report.json'))
    annotation_path.write_text(json.dumps(labels))
    old_manifest = {'candidate': 'fixture-previous-model', 'revision': 'original'}
    prediction_path.write_text(json.dumps({'judge_manifest':old_manifest,
        'predictions':[prediction(first, 'passed').model_dump(mode='json')]}))
    result = subprocess.run([sys.executable, 'scripts/check_skill_quality.py', '--annotations', str(annotation_path),  # noqa: S603 - fixed script and pytest-owned paths
        '--predictions', str(prediction_path), '--limit', '1', '--output', str(output)], capture_output=True, timeout=15)
    assert result.returncode == 0, result.stdout.decode()
    report = json.loads(output.read_text())
    assert report['judge_manifest'] == old_manifest
    assert report['quality']['case_count'] == 1 and report['quality']['counts']['tp'] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['timeout', 'credits'])
async def test_unavailable_judge_is_abstention_not_passed_or_correct_rejection(monkeypatch, failure):
    from app.services.credits import InsufficientCredits
    from app.skills.acceptance import SkillAcceptance
    async def unavailable(*args, **kwargs):
        if failure == 'credits':
            raise InsufficientCredits()
        raise TimeoutError()
    monkeypatch.setattr(SkillAcceptance, 'review', unavailable)
    case = next(c for c in dataset().cases if c.id == 'resume-evidence-check-supported')
    result = await judge_draft(case)
    assert result.status == 'not_checked' and result.issues == ['review_unavailable']
