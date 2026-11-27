"""Validate synthetic skill cases, prepare human labels or score saved judge decisions."""
import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
os.chdir(BACKEND)
from app.services.bailian import bailian_service
from app.skills.quality import (
    Annotation,
    Prediction,
    QualityDataset,
    annotation_template,
    benchmark_manifest,
    judge_draft,
    score,
)


def write_json(path, value, *, exclusive=False):
    with open(path, 'x' if exclusive else 'w', opener=lambda p, flags: os.open(p, flags, 0o600)) as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)


async def main(args):
    full_dataset = QualityDataset.model_validate_json(args.dataset.read_text())
    dataset = full_dataset.model_copy(deep=True)
    if args.limit:
        dataset.cases = dataset.cases[:args.limit]
    if args.prepare_labels:
        write_json(args.prepare_labels, annotation_template(dataset), exclusive=True)
    annotations = [Annotation.model_validate(row) for row in json.loads(args.annotations.read_text())] if args.annotations else []
    predictions = []
    judge_manifest = None
    if args.predictions:
        value = json.loads(args.predictions.read_text())
        predictions = [Prediction.model_validate(row) for row in (value['predictions'] if isinstance(value, dict) else value)]
        judge_manifest = value.get('judge_manifest') if isinstance(value, dict) else None
    elif args.run_judge:
        # Validate labels before any paid request.
        score(full_dataset, [], annotations)
        judge_manifest = benchmark_manifest(dataset)
        try:
            predictions = [await judge_draft(case) for case in dataset.cases]
        finally:
            await bailian_service.close()
    score(full_dataset, predictions, annotations)
    ids = {case.id for case in dataset.cases}
    predictions = [p for p in predictions if p.case_id in ids]
    annotations = [a for a in annotations if a.case_id in ids]
    report = {'manifest': benchmark_manifest(dataset), 'judge_manifest': judge_manifest,
        'quality': score(dataset, predictions, annotations),
        'predictions': [p.model_dump(mode='json') for p in predictions]}
    if args.output:
        write_json(args.output, report)
    print(json.dumps({'cases': len(dataset.cases), 'reviewed': report['quality']['counts']['reviewed'],
        'predictions': len(predictions), 'false_accept_rate': report['quality']['false_accept_rate'],
        'false_reject_rate': report['quality']['false_reject_rate'], 'decision_coverage': report['quality']['decision_coverage'],
        'note': 'run-judge 使用真实模型额度；默认验证与离线评分不调用模型。'}, ensure_ascii=False))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset', type=Path, default=BACKEND/'app/skills/benchmarks/development_v1.json')
    parser.add_argument('--prepare-labels', type=Path)
    parser.add_argument('--annotations', type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--predictions', type=Path)
    mode.add_argument('--run-judge', action='store_true')
    parser.add_argument('--limit', type=int, choices=range(1, 201))
    parser.add_argument('--output', type=Path)
    asyncio.run(main(parser.parse_args()))
