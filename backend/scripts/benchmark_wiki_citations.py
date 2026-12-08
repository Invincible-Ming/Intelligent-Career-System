"""Compare chat evidence with and without Wiki on the public holdout."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.models import User
from app.evaluation.config import EvaluationConfig, ExperimentConfig, SearchConfig
from app.evaluation.dataset import TestDataset
from app.evaluation.executor import RAGExecutor
from app.evaluation.llm import evaluation_llm
from app.evaluation.scope import prepare_evaluation_scope
from app.evaluation.wiki_comparison import (
    ANSWER_TOKEN_CAP,
    JUDGE_PROMPT,
    SYSTEM_PROMPT,
    PassageMatch,
    answer,
    raw_context,
    score_citations,
    wiki_context,
    wiki_digest,
)
from app.services.chat_prefetch import chat_retrieval_profile, reference_budget
from app.services.credits import maintenance_no_charge
from app.services.execution_manifest import fingerprint
from app.services.knowledge_index import knowledge_index_service
from scripts.rerank_pool_ablation import latency

DATASET = BACKEND / 'app/evaluation/public_holdout_60.json'
ARMS = ('raw', 'raw_wiki')

def summarize(cases, generated, judged):
    paired = [key for key in cases if all('ttft_ms' in generated.get((key, arm), {}) for arm in ARMS)]
    scored = [key for key in paired if key in judged and 'error' not in judged[key]]
    results = {}
    for arm in ARMS:
        rows = [generated[key, arm] for key in paired]
        citations = sum(len(generated[key, arm]['cited_ids']) for key in scored)
        supported = sum(sum(judged[key][arm].values()) for key in scored)
        results[arm] = {'paired_answers': len(rows), 'evidence_hits': sum(item['evidence_hit'] for item in rows),
            'cited_gold_evidence': sum(item['cited_gold_evidence'] for item in rows),
            'ttft_ms': latency([item['ttft_ms'] for item in rows]) if rows else None,
            'judged_answers': len(scored), 'answers_with_citations': sum(bool(generated[key, arm]['cited_ids']) for key in scored),
            'supported_citations': supported, 'total_citations': citations,
            'citation_accuracy': supported / citations if citations else None,
            'wiki_hits': sum(item['wiki_hits'] for item in rows),
            'merged_wiki_hits': sum(item['merged_wiki_hits'] for item in rows)}
    return {'groups': results, 'gained_evidence': [key for key in paired if not generated[key, 'raw']['evidence_hit']
        and generated[key, 'raw_wiki']['evidence_hit']], 'lost_evidence': [key for key in paired
        if generated[key, 'raw']['evidence_hit'] and not generated[key, 'raw_wiki']['evidence_hit']]}


def error_info(exc):
    return {'type': type(exc).__name__, 'status': getattr(exc, 'status_code', None), 'code': getattr(exc, 'code', None)}


async def run(output, concurrency):
    profile = chat_retrieval_profile()
    search = SearchConfig(**(profile | {'chunk_size': settings.CHUNK_SIZE, 'chunk_overlap': settings.CHUNK_OVERLAP}))
    configs = [EvaluationConfig(name=arm, search=search) for arm in ARMS]
    experiment = ExperimentConfig(experiment_name='public_holdout_wiki_citations', document_scope='public',
        baseline=configs[0], variants=configs[1:], test_dataset_path=str(DATASET))
    dataset = TestDataset.model_validate_json(DATASET.read_bytes())
    async with AsyncSessionLocal() as session:
        owner = await session.scalar(select(User.id).where(User.is_active.is_(True), User.is_admin.is_(True))
                                     .order_by(User.id).limit(1))
    if owner is None:
        raise RuntimeError('缺少启用的评测管理员')
    # This comparison uses the deployed index and varies only the Wiki route.
    scope = await prepare_evaluation_scope(owner_id=str(owner), config=experiment, verify_rechunking=False)
    async with AsyncSessionLocal() as session:
        await knowledge_index_service.prepare_search(session, owner)
    version = await wiki_digest(scope)
    source_ids = {row['file_sha256']: row['id'] for row in scope.corpus_documents}
    executor = RAGExecutor()
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    metadata = {'started_utc': datetime.now(UTC).isoformat(), 'scope_count': len(scope.public_document_ids),
        'dataset_sha256': scope.dataset_sha256, 'scope_and_wiki_sha256': version, 'profile': profile,
        'model': settings.chat_model, 'judge': evaluation_llm.model, 'parallel_pairs': concurrency,
        'parallel_raw_retrieval': 1,
        'answer_token_cap': ANSWER_TOKEN_CAP,
        'evidence_budget_bytes': reference_budget(SYSTEM_PROMPT), 'case_count': dataset.size,
        'stored_pipeline_versions': sorted({row['pipeline_version'] for row in scope.corpus_documents}),
        'ttft_method': 'paired_shared_raw_retrieval_time + per_arm_wiki_and_prompt_processing + streaming_first_content',
        'answer_prompt_sha256': fingerprint(SYSTEM_PROMPT), 'judge_prompt_sha256': fingerprint(JUDGE_PROMPT)}
    (output / 'metadata.json').write_text(json.dumps(metadata, indent=2, ensure_ascii=False))
    print(f"START {dataset.size} pairs · {metadata['model']} · public {metadata['scope_count']} docs · {output}", flush=True)
    generated, judged = {}, {}
    cases = [case.metadata['case_id'] for case in dataset.test_cases]
    limit = asyncio.Semaphore(concurrency)
    raw_slot = asyncio.Lock()

    def save(stage, row):
        with (output / f'{stage}.jsonl').open('a', encoding='utf-8') as fp:
            fp.write(json.dumps(row, ensure_ascii=False) + '\n')

    async def generate(index, case):
        key = case.metadata['case_id']
        async with limit:
            try:
                expected = PassageMatch.from_case(case, source_ids)
                # The local reranker has one active inference slot. Keep the
                # harness queue out of latency and overlap work with cloud generation.
                async with raw_slot:
                    started = time.perf_counter()
                    async with asyncio.timeout(90):
                        raw = await raw_context(executor, scope, configs[0], case)
                    raw_seconds = time.perf_counter() - started
            except Exception as exc:
                for arm in ARMS:
                    generated[key, arm] = {'error': error_info(exc), 'stage': 'raw_retrieval'}
                    save('answers', {'case': key, 'arm': arm, **generated[key, arm]})
                print(f'RETRIEVAL ERROR {key}: {error_info(exc)}', flush=True)
                return
            for arm in (ARMS if index % 2 == 0 else ARMS[::-1]):
                try:
                    wiki = []
                    wiki_seconds = 0.0
                    if arm == 'raw_wiki':
                        started = time.perf_counter()
                        async with asyncio.timeout(15):
                            wiki = await wiki_context(scope, case.query)
                        wiki_seconds = time.perf_counter() - started
                    result = await answer(case, raw, wiki, raw_seconds, wiki_seconds, expected)
                except Exception as exc:
                    result = {'error': error_info(exc), 'stage': 'wiki_or_answer'}
                    print(f'ANSWER ERROR {key} {arm}: {error_info(exc)}', flush=True)
                generated[key, arm] = result
                save('answers', {'case': key, 'arm': arm, 'question_type': case.metadata['question_type'], **result})
            print(f'ANSWERED {key} ({len(generated)}/{2 * dataset.size} results)', flush=True)

    async def judge(index, key):
        if any('answer' not in generated[key, arm] for arm in ARMS):
            return
        order = ARMS if index % 2 else ARMS[::-1]
        async with limit:
            try:
                decisions = await score_citations(*(generated[key, arm] for arm in order))
                item = dict(zip(order, decisions, strict=True))
            except Exception as exc:
                item = {'error': error_info(exc)}
            judged[key] = item
            save('judgments', {'case': key, **item})
            print(f'JUDGED {key} ({len(judged)}/{len(cases)} results)'+ (' ERROR' if 'error' in item else ''), flush=True)

    with maintenance_no_charge():
        await asyncio.gather(*(generate(index, case) for index, case in enumerate(dataset.test_cases)))
        await asyncio.gather(*(judge(index, key) for index, key in enumerate(cases)))
    final_scope = await prepare_evaluation_scope(owner_id=str(owner), config=experiment, verify_rechunking=False)
    report = {**metadata, **summarize(cases, generated, judged),
        'snapshot_unchanged': version == await wiki_digest(final_scope),
        'finished_utc': datetime.now(UTC).isoformat()}
    (output / 'summary.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps(report, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--concurrency', type=int, choices=range(1, 7), default=4)
    args = parser.parse_args()
    asyncio.run(run(args.out, args.concurrency))
