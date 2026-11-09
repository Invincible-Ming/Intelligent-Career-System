"""Sequential 4/8/16 Ollama embedding benchmark on public PostgreSQL chunks.

No cloud requests, cache writes, index changes or .env changes. Models are
unloaded between blocks so macOS peak footprint measurements are independent.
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
import numpy as np
from sqlalchemy import select

from app.core.config import settings
from app.core.database import AsyncSessionLocal, close_database
from app.core.models import Document, DocumentParse
from app.services.local_models import LocalEmbeddingService


async def sample_chunks(count):
    try:
        async with AsyncSessionLocal() as session:
            rows = (await session.execute(select(Document.id, DocumentParse.chunks).join(
                DocumentParse, DocumentParse.document_id == Document.id,
            ).where(Document.visibility == 'public', Document.status == 'ready').order_by(Document.id))).all()
        unique = {}
        for identifier, chunks in rows:
            for chunk in chunks:
                text = chunk['content'].strip()
                if len(text) >= 30:
                    unique.setdefault(text, str(identifier))
        ordered = sorted(unique, key=lambda text: (len(text), text))
        if len(ordered) < count:
            raise RuntimeError('Not enough unique public chunks')
        indices = np.linspace(0, len(ordered) - 1, count, dtype=int)
        texts = [ordered[i] for i in indices]
        metadata = [{'document_id': unique[t], 'sha256': hashlib.sha256(t.encode()).hexdigest(),
                     'chars': len(t)} for t in texts]
        return texts, metadata
    finally:
        await close_database()


async def unload(client):
    response = await client.post(settings.OLLAMA_BASE_URL.rstrip('/') + '/api/embed', json={
        'model': settings.OLLAMA_EMBEDDING_MODEL, 'input': [], 'keep_alive': 0,
    })
    response.raise_for_status()
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        response = await client.get(settings.OLLAMA_BASE_URL.rstrip('/') + '/api/ps')
        response.raise_for_status()
        if not any(m['name'] == settings.OLLAMA_EMBEDDING_MODEL for m in response.json()['models']):
            return
        await asyncio.sleep(.2)
    raise TimeoutError('Embedding model did not unload')


def runner_pid(blob):
    output = subprocess.check_output(['ps', '-axo', 'pid=,command='], text=True)
    pids = [int(line.strip().split(None, 1)[0]) for line in output.splitlines()
            if 'llama-server' in line and blob in line]
    if len(pids) != 1:
        raise RuntimeError(f'Expected exactly one runner, found {len(pids)}')
    return pids[0]


def footprint(pid):
    output = subprocess.check_output(['/usr/bin/footprint', '-p', str(pid)], text=True)
    return dict(re.findall(r'(phys_footprint(?:_peak)?):\s*([^\n]+)', output))


def percentile(values, ratio):
    return sorted(values)[math.ceil(len(values) * ratio) - 1]


async def run(args):
    if args.samples < 16 or args.samples % 16:
        raise ValueError('samples must be >=16 and divisible by 16')
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    texts, metadata = await sample_chunks(args.samples)
    queries = ['RAG 混合检索如何实现', 'MCP 工具调用如何控制权限', '如何准备 AI Agent 开发实习',
               'Redis 缓存一致性怎么保证', 'Python 异步接口如何处理超时', 'Docker 沙箱如何隔离文档解析',
               '简历项目经历应该怎么写', '没有实习经历如何准备求职', '向量数据库和关键词检索有什么区别',
               '多智能体工作流如何评估效果']
    instructed = ['Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery: ' + q
                  for q in queries]
    old_cache, old_batch = settings.EMBED_CACHE_ENABLED, settings.LOCAL_EMBED_BATCH_SIZE
    settings.EMBED_CACHE_ENABLED = False
    blocks, baseline, baseline_ranks = [], None, None
    async with httpx.AsyncClient(trust_env=False, timeout=120) as control:
        info = await control.post(settings.OLLAMA_BASE_URL.rstrip('/') + '/api/show',
                                  json={'model': settings.OLLAMA_EMBEDDING_MODEL})
        info.raise_for_status()
        blob = next(line.removeprefix('FROM ').strip().strip('"')
                    for line in info.json()['modelfile'].splitlines() if line.startswith('FROM '))
        ps = await control.get(settings.OLLAMA_BASE_URL.rstrip('/') + '/api/ps')
        if ps.json()['models']:
            raise RuntimeError('Run benchmark with no other Ollama model resident')
        service = LocalEmbeddingService()
        try:
            query_vectors = np.asarray(await service.embed(instructed), dtype=np.float64)
            query_vectors /= np.linalg.norm(query_vectors, axis=1, keepdims=True)
        finally:
            await service.close()
            await unload(control)
        try:
            for index, batch in enumerate([4, 8, 16, 16, 8, 4], 1):
                settings.LOCAL_EMBED_BATCH_SIZE = batch
                service = LocalEmbeddingService()
                records, calls = [], []
                original_post = service.client.post

                async def timed_post(*pos, _post=original_post, _calls=calls, **kw):
                    start = time.perf_counter()
                    response = await _post(*pos, **kw)
                    data = response.json()
                    _calls.append({'seconds': time.perf_counter() - start,
                                  'inputs': len(kw['json']['input']),
                                  'total_ns': data.get('total_duration'),
                                  'load_ns': data.get('load_duration'),
                                  'tokens': data.get('prompt_eval_count')})
                    return response

                service.client.post = timed_post
                try:
                    start = time.perf_counter()
                    # Exercise all measured input lengths, not just the shortest
                    # chunks of this length-stratified sample.
                    await service.embed(texts)
                    warm_seconds = time.perf_counter() - start
                    pid = runner_pid(blob)
                    for scenario, outer in [('bulk', len(texts)), ('current_outer_10', 10)]:
                        calls.clear()
                        start = time.perf_counter()
                        vectors = []
                        for offset in range(0, len(texts), outer):
                            vectors.extend(await service.embed(texts[offset:offset + outer]))
                        elapsed = time.perf_counter() - start
                        matrix = np.asarray(vectors, dtype=np.float64)
                        matrix /= np.linalg.norm(matrix, axis=1, keepdims=True)
                        ranks = np.argsort(-(query_vectors @ matrix.T), axis=1)[:, :10]
                        if baseline is None:
                            baseline, baseline_ranks = matrix.copy(), ranks.copy()
                        delta = float(np.max(np.abs(matrix - baseline)))
                        cosine = np.sum(matrix * baseline, axis=1)
                        record = {'scenario': scenario, 'elapsed_seconds': elapsed,
                                  'texts_per_second': len(texts) / elapsed,
                                  'requests': len(calls), 'mean_request_seconds': statistics.mean(c['seconds'] for c in calls),
                                  'p95_request_seconds': percentile([c['seconds'] for c in calls], .95),
                                  'max_abs_vector_difference': delta, 'min_cosine_to_batch4': float(min(cosine)),
                                  'top1_agreement': float(np.mean(ranks[:, 0] == baseline_ranks[:, 0])),
                                  'top10_order_agreement': float(np.mean(np.all(ranks == baseline_ranks, axis=1))),
                                  'top10_set_overlap': statistics.mean(len(set(a) & set(b))/10 for a,b in zip(ranks, baseline_ranks, strict=True)),
                                  'requests_detail': list(calls)}
                        records.append(record)
                        print(f'block={index} batch={batch} {scenario}: {elapsed:.2f}s '
                              f'{len(texts)/elapsed:.2f} texts/s requests={len(calls)} '
                              f'top10_same={record["top10_order_agreement"]:.0%}', flush=True)
                    record = {'block': index, 'batch': batch, 'warmup_seconds_excluded': warm_seconds,
                              'server_footprint': footprint(pid), 'scenarios': records}
                    blocks.append(record)
                    (output / f'block_{index}_{batch}.json').write_text(json.dumps(record, ensure_ascii=False, indent=2))
                finally:
                    await service.close()
                    await unload(control)
                await asyncio.sleep(1)
        finally:
            settings.EMBED_CACHE_ENABLED, settings.LOCAL_EMBED_BATCH_SIZE = old_cache, old_batch
    summary = {}
    for batch in (4, 8, 16):
        summary[str(batch)] = {'server_footprint_per_block': [b['server_footprint'] for b in blocks if b['batch'] == batch]}
        for scenario in ('bulk', 'current_outer_10'):
            rows = [s for b in blocks if b['batch'] == batch for s in b['scenarios'] if s['scenario'] == scenario]
            summary[str(batch)][scenario] = {'mean_total_seconds': statistics.mean(s['elapsed_seconds'] for s in rows),
                                             'seconds_per_block': [s['elapsed_seconds'] for s in rows],
                                             'request_counts': [s['requests'] for s in rows],
                                             'texts_per_second': len(texts)*len(rows)/sum(s['elapsed_seconds'] for s in rows),
                                             'min_cosine_to_batch4': min(s['min_cosine_to_batch4'] for s in rows),
                                             'max_abs_vector_difference': max(s['max_abs_vector_difference'] for s in rows),
                                             'top1_agreement': statistics.mean(s['top1_agreement'] for s in rows),
                                             'top10_order_agreement': statistics.mean(s['top10_order_agreement'] for s in rows)}
    report = {'date': '2026-11-04', 'model': settings.OLLAMA_EMBEDDING_MODEL,
              'hardware': 'Apple M2, 8GB unified memory', 'samples': len(texts), 'public_chunks': metadata,
              'queries': queries, 'order': [4,8,16,16,8,4], 'summary': summary,
              'limitations': ['Cache bypassed, concurrency 1, cold load/warmup excluded',
                              'Warmup exercises the full measured workload and length distribution',
                              'Public chunks sampled across length distribution',
                              'Vector differences are computed after L2 normalization',
                              'Retrieval consistency over sampled corpus, not labelled retrieval accuracy',
                              'Peak footprint is Ollama model runner, not entire application',
                              'current_outer_10 reproduces existing indexing caller grouping of 10 chunks']}
    (output / 'comparison.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--samples', type=int, default=96)
    parser.add_argument('--output', default='evaluation_reports/embedding_batches')
    asyncio.run(run(parser.parse_args()))
