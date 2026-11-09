"""Controlled reranker comparison on existing annotated references; no cloud calls.

Run modes in separate processes, unloading the other model first on 8GB machines.
Reference-based distractors are not exhaustive human relevance judgements.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import random
import re
import resource
import statistics
import subprocess
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
os.chdir(BACKEND)

from app.core.config import settings
from app.services.reranker_service import RerankerService


def cases(count):
    rows = json.loads((BACKEND / 'app/evaluation/test_dataset_hybrid_80_lc12.json').read_text())['test_cases']
    pool = sorted({text for row in rows for text in row['reference_contexts']})
    # One question per distinct reference group, then spread across the chapter.
    unique = list({tuple(row['reference_contexts']): row for row in rows}.values())
    rng = random.Random(20261104)
    rng.shuffle(unique)
    output = []
    for row in unique[:count]:
        positives = set(row['reference_contexts'])
        negatives = rng.sample([text for text in pool if text not in positives], 4)
        candidates = [{'content': text, 'score': 0.01, 'relevant': text in positives}
                      for text in [row['reference_contexts'][0], *negatives]]
        rng.shuffle(candidates)
        output.append((row['query'], candidates))
    return output


async def run(args):
    settings.RERANKER_PROVIDER = args.provider
    settings.EMBED_CACHE_ENABLED = False
    service = RerankerService()
    timings, ranks, details = [], [], []
    started = time.perf_counter()
    try:
        # Cold load is separated from warmed request timing.
        if args.provider == 'bge':
            await service.load()
        load_seconds = time.perf_counter() - started
        sample = cases(args.cases)
        await service.rerank(query=sample[0][0], results=sample[0][1], top_k=5)
        for query, candidates in sample:
            start = time.perf_counter()
            result = await service.rerank(query=query, results=candidates, top_k=5)
            elapsed = time.perf_counter() - start
            rank = next(i + 1 for i, row in enumerate(result) if row['relevant'])
            timings.append(elapsed)
            ranks.append(rank)
            details.append({'query': query, 'rank': rank, 'seconds': elapsed,
                            'scores': [r['score'] for r in result]})
            print(f'{args.provider} {len(timings)}/{len(sample)} rank={rank} {elapsed:.3f}s', flush=True)
        # macOS ru_maxrss is bytes. It includes this process, not the remote server.
        report = {'provider': args.provider, 'cases': len(sample), 'candidates': 5,
                  'bge_max_tokens': settings.RERANKER_MAX_LENGTH, 'qwen_window_chars': settings.QWEN_RERANK_CHARS,
                  'load_seconds': load_seconds if args.provider == 'bge' else None,
                  'mean_seconds': statistics.mean(timings),
                  'p50_seconds': statistics.median(timings), 'max_seconds': max(timings),
                  'hit_at_1': sum(r == 1 for r in ranks) / len(ranks),
                  'mrr_at_5': statistics.mean(1/r for r in ranks),
                  'ndcg_at_5': statistics.mean(1/math.log2(r+1) for r in ranks),
                  'python_peak_rss_mib': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 2**20,
                  'details': details,
                  'limitations': 'Single chapter, reference-derived labels, 1 positive + 4 distractors; not full RAG accuracy.'}
        if args.provider == 'bge' and service.device == 'mps':
            import torch
            report['mps_allocated_mib'] = torch.mps.current_allocated_memory() / 2**20
            report['mps_driver_mib'] = torch.mps.driver_allocated_memory() / 2**20
        footprint = subprocess.check_output(['/usr/bin/footprint', '-p', str(os.getpid())], text=True)
        report['macos_footprint'] = dict(re.findall(r'(phys_footprint(?:_peak)?):\s*([^\n]+)', footprint))
        if args.server_pid:
            footprint = subprocess.check_output(['/usr/bin/footprint', '-p', str(args.server_pid)], text=True)
            report['server_macos_footprint'] = dict(re.findall(r'(phys_footprint(?:_peak)?):\s*([^\n]+)', footprint))
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        Path(args.output).write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print(json.dumps({k:v for k,v in report.items() if k != 'details'}, ensure_ascii=False), flush=True)
    finally:
        await service.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--provider', choices=['bge', 'qwen'], required=True)
    parser.add_argument('--cases', type=int, default=20)
    parser.add_argument('--output', required=True)
    parser.add_argument('--server-pid', type=int, help='Qwen llama-server PID, for separate macOS footprint measurement')
    asyncio.run(run(parser.parse_args()))
