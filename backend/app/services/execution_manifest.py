"""Non-secret execution snapshots. Changed runtime requires explicit adoption."""
from __future__ import annotations

import hashlib
import json
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from urllib.parse import urlsplit

from app.core import prompts
from app.core.config import settings


class ExecutionVersionMismatch(BaseException):
    """Never let a graph retry or repair silently adopt another runtime."""


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def capture_manifest(kind, skill=None):
    kind = "match" if kind == "resume" else kind
    names = {'match': ('RESUME', 'JD', 'MATCH', 'VERIFY'), 'resume': ('RESUME', 'JD', 'MATCH', 'VERIFY'),
             'interview': ('INTERVIEW',), 'learning': ('LEARNING',),
             'chat': ('CHAT', 'CHAT_INTENT', 'SUMMARY')}.get(kind, ('CHAT',))
    prompt_hashes = {name: fingerprint(getattr(prompts, name + '_SYSTEM_PROMPT', '')) for name in names}
    models = {name: str(getattr(settings, name, '')) for name in (
        'BAILIAN_CHAT_MODEL', 'BAILIAN_SUMMARY_MODEL', 'CHAT_INTENT_MODEL', 'EMBEDDING_PROVIDER',
        'BAILIAN_EMBEDDING_MODEL', 'OLLAMA_EMBEDDING_MODEL', 'RERANKER_PROVIDER',
        'QWEN_RERANK_MODEL', 'RERANKER_MODEL', 'RERANK_CACHE_REVISION')}
    for key, value in models.items():
        if value.startswith('/'):
            models[key] = 'local:' + fingerprint(value)[:16]
    # Do not persist endpoint paths, query parameters, userinfo, local paths or keys.
    for name in ('BAILIAN_BASE_URL', 'OPENAI_BASE_URL'):
        value = getattr(settings, name, '')
        if value:
            models[name.removesuffix('_BASE_URL') + '_HOST'] = urlsplit(value).hostname or 'configured'
    if settings.CHAT_LLM_PROVIDER == 'mimo':
        models.update(CHAT_LLM_PROVIDER='mimo', MIMO_CHAT_MODEL=settings.chat_model,
                      MIMO_HOST=urlsplit(settings.MIMO_BASE_URL).hostname or 'configured')
    packages = {}
    for package in ('langgraph', 'langchain-openai'):
        try:
            packages[package] = version(package)
        except PackageNotFoundError:
            packages[package] = 'unavailable'
    runtime = Path(__file__).with_name('task_runtime.py')
    workflow = Path(__file__).parents[1] / 'agents/workflow.py'
    paths = [runtime, workflow]
    if kind == 'match':
        paths += [Path(__file__).parents[1] / relative for relative in (
            'agents/matching/verification.py', 'agents/matching/scoring.py')]
    if kind == 'chat':
        models['CHAT_INTENT_PROVIDER'] = settings.CHAT_INTENT_PROVIDER
        models['CHAT_WEB_SEARCH_PROVIDER'] = settings.web_search_provider
        paths += [Path(__file__).parents[1] / relative for relative in (
            'api/chat_api.py', 'services/chat_delivery.py', 'services/chat_intent.py', 'skills/acceptance.py',
            'skills/contracts.py', 'skills/sources.py', 'services/chat_prefetch.py', 'services/knowledge_search_policy.py',
            'services/context_offload.py', 'services/subagent_runtime.py', 'services/chat_workspace.py',
            'services/workspace_protocol.py',
            'services/research.py', 'services/retrieval_context.py', 'services/chunk_context.py', 'services/bm25_service.py',
            'services/knowledge_service.py', 'services/knowledge_index.py', 'services/document_projection.py',
            'services/hybrid_search.py', 'services/retrieval_access.py')]
    code = {str(path.relative_to(Path(__file__).parents[1])): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in paths if path.is_file()}
    snapshot = {'schema_version': 1, 'kind': kind, 'models': models, 'prompts': prompt_hashes,
                'packages': packages, 'runtime': code,
                'limits': {name: getattr(settings, name) for name in (
                    'MAX_MODEL_CALLS_PER_OPERATION', 'MATCH_TOTAL_TIMEOUT', 'PLAN_TOTAL_TIMEOUT')},
                'retrieval': {name: getattr(settings, name) for name in (
                    'EMBEDDING_DIMENSION', 'RERANKER_ENABLED', 'RERANKER_CANDIDATE_K', 'RERANKER_TOP_K',
                    'RERANKER_MAX_LENGTH', 'QWEN_RERANK_CHARS', 'HYBRID_RECALL_K',
                    'HYBRID_RRF_DENSE_WEIGHT', 'HYBRID_RRF_BM25_WEIGHT',
                    'HYBRID_OVERLAP_FILTER', 'HYBRID_OVERLAP_THRESHOLD')},
                'acceptance': {name: getattr(settings, name) for name in (
                    'SKILL_ACCEPTANCE_ENABLED', 'SKILL_ACCEPTANCE_TIMEOUT', 'SKILL_ACCEPTANCE_MAX_OUTPUT_TOKENS')}}
    if skill is not None:
        snapshot['skill'] = {'id': skill.name, 'version': skill.version, 'instructions_hash': fingerprint(skill.instructions),
                             'contract': skill.acceptance.summary() if skill.acceptance else None}
    if kind == 'match':
        snapshot['generation'] = {'options': settings.match_model_options,
                                  'max_output_tokens': settings.MODEL_MAX_OUTPUT_TOKENS}
    if kind == 'chat':
        snapshot['generation'] = {'options': settings.chat_model_options,
                                  'max_output_tokens': settings.CHAT_MAX_OUTPUT_TOKENS}
    if kind in ('interview', 'learning'):
        output_limit = (settings.INTERVIEW_MODEL_MAX_OUTPUT_TOKENS
                        if kind == 'interview' else settings.MODEL_MAX_OUTPUT_TOKENS)
        snapshot['generation'] = {'options': settings.plan_model_options,
                                  'max_output_tokens': output_limit}
    return {**snapshot, 'fingerprint': fingerprint(snapshot)}


def compatible(saved, current):
    return bool(saved) and saved.get('fingerprint') == current.get('fingerprint')
