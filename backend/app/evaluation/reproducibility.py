"""Non-secret, versioned evaluation evidence. Metadata snapshots never claim deterministic cloud output."""
from __future__ import annotations

import re
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from app.core.config import settings
from app.core.prompts import RAG_ANSWER_SYSTEM_PROMPT, RAG_REFLECTION_SYSTEM_PROMPT
from app.evaluation.llm import evaluation_llm
from app.services.chat_prefetch import chat_retrieval_profile
from app.services.execution_manifest import capture_manifest, fingerprint


def runtime_snapshot():
    files = ('evaluation/executor.py', 'evaluation/ragas_adapter.py', 'services/hybrid_search.py',
             'services/knowledge_index.py', 'services/local_models.py', 'services/reranker_service.py',
             'services/chunk_context.py', 'services/retrieval_context.py', 'services/bm25_service.py',
             'services/document_projection.py', 'services/retrieval_access.py', 'services/chat_prefetch.py',
             'services/chat_evidence.py', 'services/retrieval_selection.py', 'evaluation/runner.py',
             'evaluation/wiki_comparison.py', 'services/public_wiki.py')
    root = Path(__file__).parents[1]
    packages = {}
    for package in ('ragas', 'langchain-core', 'pydantic'):
        try:
            packages[package] = version(package)
        except PackageNotFoundError:
            packages[package] = 'unavailable'
    return {'execution': capture_manifest('chat'), 'evaluator_provider': evaluation_llm.provider,
        'chat_retrieval_policy': chat_retrieval_profile(),
        'packages': packages,
        'evaluator_model': evaluation_llm.model, 'rag_prompts': {
            'answer': fingerprint(RAG_ANSWER_SYSTEM_PROMPT), 'reflection': fingerprint(RAG_REFLECTION_SYSTEM_PROMPT)},
        'implementation': {name: fingerprint((root / name).read_text()) for name in files},
        'metric_budget': {'calls': settings.EVALUATION_METRIC_MAX_CALLS,
                          'tokens': settings.EVALUATION_METRIC_MAX_OUTPUT_TOKENS,
                          'retries': settings.EVALUATION_METRIC_MAX_RETRIES}}


async def local_model_artifacts():
    models = {}
    if settings.EMBEDDING_PROVIDER == 'ollama':
        models['embedding'] = settings.OLLAMA_EMBEDDING_MODEL
    if settings.RERANKER_PROVIDER == 'qwen':
        models['reranker'] = settings.QWEN_RERANK_MODEL
    output = {kind: {'model': name, 'digest': None, 'verification': 'unavailable'} for kind, name in models.items()}
    if not models:
        return output
    endpoint = urlsplit(settings.OLLAMA_BASE_URL)
    if endpoint.hostname not in ('localhost', '127.0.0.1', '::1') or endpoint.username or endpoint.password:
        return output
    try:
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=1.5) as client:
            response = await client.get(settings.OLLAMA_BASE_URL.rstrip('/') + '/api/tags')
            response.raise_for_status()
            inventory = response.json().get('models', [])
        for kind, name in models.items():
            row = next((r for r in inventory if str(r.get('name', r.get('model', ''))).removesuffix(':latest')
                        == name.removesuffix(':latest')), {})
            digest = str(row.get('digest', '')).removeprefix('sha256:')
            if re.fullmatch('[0-9a-f]{64}', digest):
                output[kind].update(digest='sha256:' + digest, verification='ollama_reported_manifest')
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        pass  # Do not start a model service, download weights or expose endpoint failures.
    return output


def artifact_drift(before, after):
    return any(row.get('digest') and (after.get(key) or {}).get('digest')
        and row['digest'] != after[key]['digest'] for key, row in before.items())


def build_snapshot(config, dataset, scope, dataset_sha256, artifacts):
    runtime = runtime_snapshot()
    snapshot = {'version': 1, 'runtime': runtime, 'design': config.design,
        'dataset': {'file_sha256': dataset_sha256, 'selected_cases_sha256': fingerprint(
            [case.model_dump(mode='json') for case in dataset.test_cases]), 'size': dataset.size},
        'corpus': {'documents': list(scope.corpus_documents), 'document_count': len(scope.document_ids),
                   'fingerprint': fingerprint(list(scope.corpus_documents)) if scope.corpus_documents else None,
                   'index_scope': '核对数据库就绪状态、模型签名及版本标记；未导出或逐字节冻结向量索引'},
        'variants': [item.model_dump(mode='json') for item in [config.baseline, *config.variants]],
        'execution': {'concurrency': config.max_concurrency, 'timeout_seconds': config.timeout_seconds},
        'local_artifacts': artifacts,
        'scope': '文档、分块和配置版本记录；本地摘要来自 Ollama 清单，未逐字节核验权重。云模型仅能记录提供商模型名，不保证输出可复现。'}
    return {**snapshot, 'fingerprint': fingerprint(snapshot)}
