"""Compare Qwen GGUF reranking ubatch 512/1024 sequentially, no cloud calls.

Uses production splitting/scoring and the same reference-derived candidates in
ABBA order. Dedicated port, fresh server per block, no changes to backend/.env.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
os.chdir(BACKEND)

import httpx
from benchmark_local_rerankers import cases
from local_reranker import command

from app.core.config import settings
from app.services.local_models import rerank_headers
from app.services.reranker_service import RerankerService


def percentile(values, ratio):
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * ratio) - 1)]


def footprint(pid):
    text = subprocess.check_output(['/usr/bin/footprint', '-p', str(pid)], text=True)
    return dict(re.findall(r'(phys_footprint(?:_peak)?):\s*([^\n]+)', text))


async def run(args):
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    settings.RERANKER_PROVIDER = 'qwen'
    settings.QWEN_RERANK_URL = f'http://127.0.0.1:{args.port}'
    settings.EMBED_CACHE_ENABLED = False
    sample = cases(args.cases)
    if not sample:
        raise ValueError('Empty benchmark')
    rerank_headers()
    base_command = command()
    # Exclusive sequential experiment: never compete with another resident reranker.
    async with httpx.AsyncClient(trust_env=False, timeout=2) as client:
        for port in (args.port, 8091):
            try:
                await client.get(f'http://127.0.0.1:{port}/health')
            except httpx.TransportError:
                continue
            raise RuntimeError(f'Port {port} already has a service. Stop it before benchmarking.')
    dataset = [{'query': q, 'candidates': c} for q, c in sample]
    (output / 'candidates.json').write_text(json.dumps(dataset, ensure_ascii=False, indent=2))
    blocks = []
    for block, size in enumerate([512, 1024, 1024, 512], 1):
        args_cmd = list(base_command)
        args_cmd[args_cmd.index('--ubatch-size') + 1] = str(size)
        log_path = output / f'block_{block}_{size}.log'
        service = RerankerService()
        started = time.perf_counter()
        with log_path.open('w') as log:
            process = subprocess.Popen(args_cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
            try:
                async with httpx.AsyncClient(trust_env=False, timeout=2) as client:
                    while True:
                        if process.poll() is not None:
                            raise RuntimeError(f'Server failed: {log_path}')
                        try:
                            response = await client.get(settings.QWEN_RERANK_URL + '/health')
                            if response.status_code == 200:
                                break
                        except httpx.TransportError:
                            pass
                        if time.perf_counter() - started > 90:
                            raise TimeoutError('Server startup timed out')
                        await asyncio.sleep(.2)
                load_seconds = time.perf_counter() - started
                # Independent warm-up queries, excluded from request timings.
                for query in ['解释检索增强生成', '开发智能体需要哪些工具', '怎样准备后端实习']:
                    await service.rerank(query=query, results=sample[0][1], top_k=5)
                details = []
                for query, candidates in sample:
                    before = time.perf_counter()
                    result = await service.rerank(query=query, results=candidates, top_k=5)
                    elapsed = time.perf_counter() - before
                    rank = next(i + 1 for i, row in enumerate(result) if row['relevant'])
                    details.append({'query': query, 'seconds': elapsed, 'positive_rank': rank,
                                    'ranking': [hashlib.sha256(row['content'].encode()).hexdigest() for row in result],
                                    'scores': [row['score'] for row in result]})
                    print(f'block={block} ubatch={size} {len(details)}/{len(sample)} {elapsed:.3f}s rank={rank}', flush=True)
                record = {'block': block, 'ubatch': size, 'load_seconds': load_seconds,
                          'server_footprint': footprint(process.pid), 'details': details}
                tokens = [int(n) for n in re.findall(r'n_tokens = (\d+), truncated', log_path.read_text())]
                record['token_lengths_including_warmup'] = {
                    'windows': len(tokens), 'max_tokens': max(tokens, default=0),
                    'over_512': sum(n > 512 for n in tokens),
                }
                blocks.append(record)
                (output / f'block_{block}_{size}.json').write_text(json.dumps(record, ensure_ascii=False, indent=2))
            finally:
                await service.close()
                process.terminate()
                try:
                    await asyncio.to_thread(process.wait, timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    await asyncio.to_thread(process.wait)
        # Allow Metal resources of the exited process to be reclaimed.
        await asyncio.sleep(1)
    summary = {}
    for size in (512, 1024):
        details = [r for b in blocks if b['ubatch'] == size for r in b['details']]
        times = [r['seconds'] for r in details]
        summary[str(size)] = {
            'requests': len(details), 'distinct_questions': len(sample),
            'mean_seconds': statistics.mean(times), 'p50_seconds': statistics.median(times),
            'p95_seconds': percentile(times, .95), 'max_seconds': max(times),
            'hit_at_1': statistics.mean(r['positive_rank'] == 1 for r in details),
            'mrr_at_5': statistics.mean(1/r['positive_rank'] for r in details),
            'ndcg_at_5': statistics.mean(1/math.log2(r['positive_rank']+1) for r in details),
            'memory_per_block': [b['server_footprint'] for b in blocks if b['ubatch'] == size],
        }
    comparison = []
    for left, right in [(blocks[0], blocks[1]), (blocks[3], blocks[2])]:
        for a, b in zip(left['details'], right['details'], strict=True):
            a_scores = dict(zip(a['ranking'], a['scores'], strict=True))
            b_scores = dict(zip(b['ranking'], b['scores'], strict=True))
            comparison.append({'query': a['query'], 'same_ranking': a['ranking'] == b['ranking'],
                               'max_score_difference': max(abs(a_scores[k] - b_scores[k]) for k in a_scores)})
    report = {'model': settings.QWEN_RERANK_MODEL, 'order': [512, 1024, 1024, 512],
              'window_chars': settings.QWEN_RERANK_CHARS, 'context_tokens': 4096,
              'configured_batch_tokens': 2048, 'parallel': 1, 'threads': 4,
              'summary': summary, 'paired_comparisons': comparison,
              'full_ranking_agreement': statistics.mean(r['same_ranking'] for r in comparison),
              'max_score_difference': max(r['max_score_difference'] for r in comparison),
              'notes': ['Single chapter, reference-derived relevance labels, no cloud model or embeddings',
                        'Warm timings exclude server load and three warm-up requests',
                        'Server may clamp logical batch to ubatch for rank pooling; consult logs',
                        'Not full-corpus RAG accuracy; 20 questions repeated does not create 40 independent labels']}
    (output / 'comparison.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cases', type=int, default=20)
    parser.add_argument('--port', type=int, default=18091)
    parser.add_argument('--output', default='evaluation_reports/qwen_microbatch')
    asyncio.run(run(parser.parse_args()))
