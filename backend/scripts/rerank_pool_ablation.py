"""Compare local Qwen reranking pools on the public 20-question dataset."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import statistics
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from sqlalchemy import select

BACKEND = Path(__file__).resolve().parents[1]
DATASET = BACKEND / 'app/evaluation/public_regression_20.json'
POOLS = (20, 12, 8)
RANK_STAGES = ('vector', 'keyword', 'fusion', 'rerank', 'selection')


def shingles(text):
    normalized = ''.join(text.casefold().split())
    return {normalized[i:i + 8] for i in range(len(normalized) - 7)}


def matches(text, references):
    actual = shingles(text)
    return any(expected and actual and 2 * len(expected & actual) >= min(len(expected), len(actual))
               for expected in references)


def first_match(items, is_match):
    return next((rank for rank, item in enumerate(items, 1) if is_match(item)), None)


def latency(values):
    ordered = sorted(values)
    rank = 0.95 * (len(ordered) - 1)
    lower = int(rank)
    p95 = ordered[lower] + (rank - lower) * (ordered[min(lower + 1, len(ordered) - 1)] - ordered[lower])
    return {'p50': round(statistics.median(ordered), 2), 'p95': round(p95, 2)}


def summarize(rows):
    summaries = []
    for mode in ('bypass', 'hit'):
        for k in POOLS:
            samples = [row for row in rows if row['cache'] == mode and row['pool'] == k]
            misses = [row for row in samples if not row['hit']]
            summaries.append({
                'cache': mode, 'pool': k, 'samples': len(samples),
                'retrieval_ms': latency([row['retrieval_ms'] for row in samples]),
                'rerank_ms': latency([row['rerank_ms'] for row in samples]),
                'unique_windows': latency([row['unique_windows'] for row in samples]),
                'hits': len(samples) - len(misses),
                'empty': sum(row['references'] == 0 for row in samples),
            })
    lost = []
    by_case = {(r['cache'], r['round'], r['case'], r['pool']): r for r in rows}
    for row in rows:
        if row['pool'] == 20 or row['hit']:
            continue
        key = (row['cache'], row['round'], row['case'])
        baseline = by_case[(*key, 20)]
        if not baseline['hit']:
            continue
        if row['fusion_hit']:
            reason = 'evidence_in_pool_but_missing_from_final_references'
        elif baseline['fusion_hit']:
            reason = 'evidence_dropped_from_fusion_pool'
        else:
            reason = 'evidence_not_directly_matched_in_baseline_pool'
        lost.append(evidence_record(row) | {'reason': reason})
    return summaries, lost


def evidence_record(row):
    return {key: row[key] for key in ('cache', 'round', 'case', 'pool', 'query', 'evidence_ranks')}


async def benchmark(args):
    from app.core.config import settings
    from app.core.database import AsyncSessionLocal, close_database
    from app.core.models import User
    from app.evaluation.config import EvaluationConfig, ExperimentConfig, SearchConfig
    from app.evaluation.dataset import TestDataset
    from app.evaluation.executor import RAGExecutor
    from app.evaluation.scope import prepare_evaluation_scope, validate_scope_access
    from app.services import local_models
    from app.services.bm25_service import bm25_service
    from app.services.chat_prefetch import chat_retrieval_profile
    from app.services.knowledge_index import knowledge_index_service
    from app.services.milvus_service import milvus_service
    from app.services.redis_pool import close_pool
    from app.services.rerank_cache import RerankCache
    from app.services.retrieval_trace import RetrievalTrace

    if (settings.EMBEDDING_PROVIDER, settings.RERANKER_PROVIDER) != ('ollama', 'qwen') or any(
        urlsplit(url).hostname not in ('127.0.0.1', 'localhost', '::1')
        for url in (settings.OLLAMA_BASE_URL, settings.QWEN_RERANK_URL)
    ):
        raise SystemExit('此评测要求本机 Ollama Embedding 和 Qwen 重排。')

    profile = chat_retrieval_profile()
    expected = {'candidate_k': 20, 'top_k': 4, 'rerank_keep_ratio': 0.15, 'overlap_filter': True,
                'reference_max_chars': 600, 'reference_window': 'query', 'enable_reranker': True}
    if any(profile[key] != value for key, value in expected.items()):
        raise SystemExit('当前聊天配置与本次实验的固定条件不一致。')
    configs = {k: EvaluationConfig(name=f'pool_{k}', search=SearchConfig(
        **(profile | {'fusion_k': k, 'chunk_size': settings.CHUNK_SIZE, 'chunk_overlap': settings.CHUNK_OVERLAP}),
    )) for k in POOLS}
    experiment = ExperimentConfig(experiment_name='rerank_pool_ablation', document_scope='public',
        baseline=configs[20], variants=[configs[k] for k in POOLS[1:]], test_dataset_path=str(DATASET))
    dataset = TestDataset.model_validate_json(DATASET.read_bytes())
    if args.case is not None and not 1 <= args.case <= dataset.size:
        raise SystemExit(f'题号必须在 1 到 {dataset.size} 之间。')
    cases = [args.case] if args.case is not None else list(range(1, dataset.size + 1))

    # Use the real two-tier cache with an experiment-only namespace. Disabling
    # it for the bypass arm changes only this standalone process.
    namespace = uuid4().hex

    class ExperimentCache(RerankCache):
        initial = None

        def keys(self, query, documents):
            return [f'{key}:ablation:{namespace}' for key in super().keys(query, documents)]

        async def lookup(self, keys):
            found = await super().lookup(keys)
            if self.initial is None:
                self.initial = len(set(keys)), len(found)
            return found

    cache = ExperimentCache()
    original_cache = local_models.rerank_cache
    original_enabled = settings.RERANK_CACHE_ENABLED
    executor = RAGExecutor()

    try:
        async with AsyncSessionLocal() as session:
            admins = select(User.id).where(User.is_admin.is_(True), User.is_active.is_(True))
            if args.owner_id is not None:
                admins = admins.where(User.id == args.owner_id)
            owner = await session.scalar(admins.order_by(User.id).limit(1))
        if owner is None:
            raise SystemExit('找不到可用于公共评测的启用管理员账号。')
        scope = await prepare_evaluation_scope(owner_id=str(owner), config=experiment)
        async with AsyncSessionLocal() as session:
            # Match the normal evaluation boot path for the in-process BM25 index.
            await knowledge_index_service.prepare_search(session, owner)
        source_ids = {row['file_sha256']: row['id'] for row in scope.corpus_documents}
        references = {}
        for number in cases:
            case = dataset.test_cases[number - 1]
            references[number] = (source_ids[case.metadata['source_sha256']],
                                  [shingles(text) for text in case.reference_contexts])
        evidence_sources = {source_id for source_id, _ in references.values()}
        candidate_content = {(chunk.document_id, hashlib.sha256(chunk.content.encode()).hexdigest()): chunk.content
                             for chunk in bm25_service.chunks if chunk.document_id in evidence_sources}
        print(f'公共资料 {len(scope.document_ids)} 份，本次检查 {len(cases)} 道开发回归题。', flush=True)
        local_models.rerank_cache = cache

        async def measure(case_number, k, mode, round_number):
            case = dataset.test_cases[case_number - 1]
            trace = RetrievalTrace(include_candidates=True)
            cache.initial = None
            started = time.perf_counter()
            with trace.capture():
                async with asyncio.timeout(120):
                    bundle = await executor._retrieve_bundle(
                        query=case.query, config=configs[k], owner_id=scope.owner_id,
                        allowed_document_ids=list(scope.document_ids), public_document_ids=list(scope.public_document_ids),
                        document_type=case.document_type,
                    )
            elapsed = (time.perf_counter() - started) * 1000
            rerank_ms = next((row['duration_ms'] for row in trace.rows
                              if row['stage'] == 'rerank' and 'duration_ms' in row), 0)
            candidates = {row['stage']: row['candidates'] for row in trace.rows if 'candidates' in row}
            windows, hits = cache.initial or (0, 0)
            if mode == 'bypass' and hits or mode == 'hit' and hits != windows:
                raise RuntimeError(f'缓存条件不成立 ({mode}, 题 {case_number}, pool {k}, {hits}/{windows})')
            if bundle['context_delivery']['tool_error']:
                raise RuntimeError(f'引用处理出错 (题 {case_number}, pool {k})')
            source_id, refs = references[case_number]
            fitted = bundle['reference_rows']

            def match_chunk(row):
                return row['document_id'] == source_id and matches(candidate_content[(source_id, row['chunk_hash'])], refs)

            ranks = {stage: first_match(candidates.get(stage, ()), match_chunk) for stage in RANK_STAGES}
            ranks['references'] = first_match(fitted, lambda row:
                str(row['document_id']) == source_id and matches(row['content'], refs))
            return {'case': case_number, 'query': case.query, 'cache': mode, 'round': round_number,
                'pool': k, 'retrieval_ms': round(elapsed, 2), 'rerank_ms': rerank_ms,
                'unique_windows': windows, 'cache_hits': hits, 'references': len(fitted),
                'fused_candidates': len(candidates.get('fusion', ())), 'evidence_ranks': ranks,
                'fusion_hit': ranks['fusion'] is not None, 'hit': ranks['references'] is not None}

        # Warm the local models and every query. The largest fusion pool also
        # seeds the isolated cache for the other two pools.
        settings.RERANK_CACHE_ENABLED = True
        for progress, case in enumerate(cases, 1):
            await measure(case, 20, 'warmup', 0)
            if progress % 5 == 0 or progress == len(cases):
                print(f'预热 {progress}/{len(cases)}', flush=True)
        rows = []
        for mode in ('bypass', 'hit'):
            settings.RERANK_CACHE_ENABLED = mode == 'hit'
            for round_number in range(1, args.rounds + 1):
                for progress, case in enumerate(cases, 1):
                    offset = (case + round_number) % len(POOLS)
                    for k in POOLS[offset:] + POOLS[:offset]:
                        rows.append(await measure(case, k, mode, round_number))
                    if progress % 5 == 0 or progress == len(cases):
                        print(f'{mode} 第 {round_number}/{args.rounds} 轮，{progress}/{len(cases)} 题', flush=True)
                await validate_scope_access(scope)
        if hashlib.sha256(DATASET.read_bytes()).hexdigest() != scope.dataset_sha256:
            raise RuntimeError('运行期间题集发生变化。')
        summary, lost = summarize(rows)
        report = {'dataset': dataset.name, 'reference_status': dataset.reference_status,
                  'dataset_sha256': scope.dataset_sha256, 'public_documents': len(scope.document_ids),
                  'settings': profile, 'rounds': args.rounds, 'case_numbers': cases, 'results': summary,
                  'lost_evidence': lost, 'missed_evidence': [evidence_record(row) for row in rows if not row['hit']],
                  'samples': rows}
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        print('| 缓存 | 候选 | 检索 P50 / P95 (ms) | 重排 P50 / P95 (ms) | 命中@4 | 空结果 |')
        print('|---|---:|---:|---:|---:|---:|')
        for row in summary:
            total, rerank = row['retrieval_ms'], row['rerank_ms']
            print(f"| {row['cache']} | {row['pool']} | {total['p50']} / {total['p95']} | "
                  f"{rerank['p50']} / {rerank['p95']} | {row['hits']}/{row['samples']} | {row['empty']} |")
    finally:
        local_models.rerank_cache = original_cache
        settings.RERANK_CACHE_ENABLED = original_enabled
        await local_models.close_local_models()
        await milvus_service.close()
        await close_pool()
        await close_database()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--owner-id', type=UUID, help='用于评测的管理员 UUID，默认选取一个启用的管理员。')
    parser.add_argument('--case', type=int, help='只复测这个题号，从 1 开始。')
    parser.add_argument('--rounds', type=int, choices=range(1, 6), default=3)
    parser.add_argument('--out', type=Path)
    args = parser.parse_args()
    suffix = f'-case-{args.case}' if args.case is not None else ''
    args.out = (args.out or BACKEND.parent / f'deploy/.local/rerank-pool-ablation{suffix}.json').resolve()
    sys.path.insert(0, str(BACKEND))
    os.chdir(BACKEND)
    asyncio.run(benchmark(args))


if __name__ == '__main__':
    main()
