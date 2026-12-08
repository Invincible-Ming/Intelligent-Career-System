"""Local-only retrieval regressions: no models, database or paid requests."""
import json
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from app.core.config import settings
from app.evaluation.config import SearchConfig
from app.services.hybrid_search import HybridSearchService, rrf_fusion
from app.services.knowledge_search_policy import KnowledgeSearchPolicy
from app.services.retrieval_selection import heading_only, select_distinct
from app.services.retrieval_trace import RetrievalTrace


def row(n, *, document='doc', content=None):
    return {'document_id': document, 'document_type': 'knowledge',
            'content': content or f'技术内容 {n}', 'score': 1 / (n + 1)}


@pytest.mark.parametrize('text', ['## 数据', '章节：数据\n## 数据', '## 第一节\n### 子节',
                                  '数据\n===', '数据\n---', '', '章节：数据'])
def test_structural_hits_are_not_evidence(text):
    assert heading_only(text)


@pytest.mark.parametrize('text', ['TTL=30s', '是', '工作经历包含三年开发经验', '#include <stdio.h>',
    '## 数据\n2025 年完成 80 个项目。', '| 指标 | 数值 |\n| --- | --- |\n| 数量 | 80 |',
    '```python\n# comment\n```', '章节：数据\n数量为 80', '---', '##'])
def test_short_facts_tables_and_code_survive(text):
    assert not heading_only(text)


@pytest.mark.parametrize('enabled', [True, False])
def test_heading_guard_backfills_before_top_k_even_without_overlap_filter(enabled):
    rows = [row(0, content='## 数据'), row(1, content='章节：概览\n## 概览'),
            row(2, content='TTL=30s'), row(3, content='数量为 80'), row(4)]
    assert select_distinct(rows, top_k=2, enabled=enabled) == rows[2:4]


@pytest.mark.asyncio
async def test_heading_score_does_not_raise_relative_relevance_floor(monkeypatch):
    from app.services import hybrid_search as module
    service = HybridSearchService()
    rows = [row(0, content='## 数据'), row(1, content='数量为 80')]
    monkeypatch.setattr(service, '_dense_search', AsyncMock(return_value=rows))
    monkeypatch.setattr(service, '_keyword_search', AsyncMock(return_value=[]))
    monkeypatch.setattr(module.reranker_service, 'rerank', AsyncMock(return_value=[
        dict(rows[0], score=.9), dict(rows[1], score=.08)]))
    result = await service.search(query='数据', enable_reranker=True, overlap_filter=False,
        min_relevance=.01, relevance_ratio=.15, include_context=False)
    assert [r['content'] for r in result] == ['数量为 80']


@pytest.mark.asyncio
@pytest.mark.parametrize('mode,rerank', [('dense', False), ('bm25', False), ('hybrid', False), ('hybrid', True)])
async def test_every_evaluation_strategy_backfills_heading_only_hits(monkeypatch, mode, rerank):
    from app.evaluation import executor
    from app.evaluation.config import EvaluationConfig
    rows = [row(0, content='## 数据'), row(1, content='正文事实'), row(2, content='第二条事实')]
    search = AsyncMock(return_value=rows)
    monkeypatch.setattr(executor.bm25_service, 'search', search)
    monkeypatch.setattr(executor.rag_executor, '_dense_search', search)
    monkeypatch.setattr(executor.hybrid_search_service, '_dense_search', search)
    monkeypatch.setattr(executor.hybrid_search_service, '_keyword_search', AsyncMock(return_value=[]))
    monkeypatch.setattr(executor.reranker_service, 'rerank', AsyncMock(side_effect=lambda **kw: kw['results']))
    config = EvaluationConfig(name='headings', search={'search_mode': mode, 'enable_reranker': rerank,
        'top_k': 2, 'overlap_filter': False})
    result = await executor.rag_executor._retrieve_rows(query='query', config=config,
        owner_id='owner', allowed_document_ids=['doc'], document_type=None)
    assert [r['content'] for r in result] == ['正文事实', '第二条事实']


@pytest.mark.asyncio
async def test_chat_and_evaluation_submit_identical_hybrid_candidates_and_select_the_same_evidence(monkeypatch):
    from app.evaluation import executor
    from app.evaluation.config import EvaluationConfig
    from app.services.chat_prefetch import chat_retrieval_profile
    from app.services.retrieval_selection import chunk_identity

    monkeypatch.setattr(settings, 'HYBRID_RECALL_K', 20)
    monkeypatch.setattr(settings, 'RERANKER_CANDIDATE_K', 12)
    monkeypatch.setattr(settings, 'CHAT_PREFETCH_TOP_K', 4)
    monkeypatch.setattr(settings, 'RERANKER_TOP_K', 5)
    monkeypatch.setattr(settings, 'RERANKER_ENABLED', True)
    monkeypatch.setattr(settings, 'CHAT_PREFETCH_MIN_SCORE', .01)
    monkeypatch.setattr(settings, 'CHAT_PREFETCH_KEEP_RATIO', .15)
    rows = [row(0, content='## 数据'), *[row(i, document=f'doc-{i}') for i in range(1, 20)]]
    service = executor.hybrid_search_service
    monkeypatch.setattr(service, '_dense_search', AsyncMock(return_value=rows))
    monkeypatch.setattr(service, '_keyword_search', AsyncMock(return_value=rows))
    scores = [.98, .5, .42, .27, .2, .18, .12, .1, .09, .05, .04, .02]
    rank = AsyncMock(side_effect=lambda **kw: [dict(r, score=s) for r, s in zip(kw['results'], scores, strict=True)])
    monkeypatch.setattr(executor.reranker_service, 'rerank', rank)
    args = {'query': '数据', 'owner_id': 'owner', 'allowed_document_ids': [r['document_id'] for r in rows],
            'document_type': 'knowledge'}
    profile = chat_retrieval_profile()
    online = await service.search(**args, top_k=profile['top_k'], min_relevance=profile['rerank_min_score'],
                                  relevance_ratio=profile['rerank_keep_ratio'], include_context=False)
    trace = RetrievalTrace(include_candidates=True)
    with trace.capture():
        evaluated = await executor.rag_executor._retrieve_rows(
            **args, config=EvaluationConfig(name='current', search=profile))

    assert rank.await_count == 2
    online_inputs, evaluation_inputs = (call.kwargs['results'] for call in rank.await_args_list)
    assert online_inputs == evaluation_inputs
    assert len(online_inputs) == 12 and online_inputs[0]['content'] == '## 数据'
    assert [chunk_identity(r) for r in evaluated] == [chunk_identity(r) for r in online]
    assert [r['document_id'] for r in evaluated] == ['doc-1', 'doc-2', 'doc-3', 'doc-4']
    assert service._dense_search.await_args.kwargs['top_k'] == service._keyword_search.await_args.kwargs['top_k'] == 20
    for stage in ('rerank', 'selection'):
        entries = [r for r in trace.rows if r['stage'] == stage]
        assert len(entries) == 1 and 'duration_ms' in entries[0] and 'candidates' in entries[0]


@pytest.mark.asyncio
@pytest.mark.parametrize('recall', [None, 40])
async def test_budgets_acl_backfill_and_content_free_trace(monkeypatch, recall):
    from app.services import hybrid_search as module
    service = HybridSearchService()
    text = ''.join(chr(0x4e00 + i) for i in range(180))
    candidates = [row(0, content=text), row(1, content=text + '相同内容的尾注')]
    candidates += [row(n, document=f'other-{n}') for n in range(2, 20)]
    dense, keyword = AsyncMock(return_value=candidates), AsyncMock(return_value=candidates)
    monkeypatch.setattr(service, '_dense_search', dense)
    monkeypatch.setattr(service, '_keyword_search', keyword)
    ranked = AsyncMock(side_effect=lambda **kw: kw['results'][:kw['top_k']])
    monkeypatch.setattr(module.reranker_service, 'rerank', ranked)
    enrich = AsyncMock(side_effect=lambda results, **_: results)
    monkeypatch.setattr(module, 'enrich_results', enrich)
    monkeypatch.setattr(settings, 'HYBRID_RECALL_K', 20)
    monkeypatch.setattr(settings, 'RERANKER_CANDIDATE_K', 20)
    trace = RetrievalTrace(include_candidates=True)
    with trace.capture():
        results = await service.search(query='私密问题', owner_id='owner', top_k=5,
            allowed_document_ids=['doc'], public_document_ids=['public'], recall_k=recall,
            enable_reranker=True, overlap_filter=True)
    assert len(results) == 5 and results[-1]['document_id'] == 'other-5'
    for call in (dense.call_args, keyword.call_args):
        assert call.kwargs['top_k'] == (recall or 20)
        assert call.kwargs['owner_id'] == 'owner'
        assert call.kwargs['allowed_document_ids'] == ['doc']
        assert call.kwargs['public_document_ids'] == ['public']
    assert ranked.call_args.kwargs['top_k'] == 20  # No early Top-5 truncation.
    assert len(enrich.call_args.args[0]) == 5  # Enrich only selected evidence.
    counts = {r['stage']: r['result_count'] for r in trace.rows if 'result_count' in r}
    assert counts == {'vector': 20, 'keyword': 20, 'fusion': 20, 'rerank': 20, 'selection': 5}
    serialized = json.dumps(trace.rows, ensure_ascii=False)
    assert '私密问题' not in serialized and text not in serialized and '技术内容' not in serialized
    assert all(len(r['candidates']) == r['result_count'] for r in trace.rows if 'candidates' in r)


@pytest.mark.asyncio
async def test_empty_acl_does_not_search(monkeypatch):
    service = HybridSearchService()
    search = AsyncMock(side_effect=AssertionError('must not retrieve'))
    monkeypatch.setattr(service, '_dense_search', search)
    assert await service.search(query='query', allowed_document_ids=[]) == []
    search.assert_not_called()


@pytest.mark.asyncio
async def test_weak_chat_hits_are_removed_before_context_read_and_not_for_rrf(monkeypatch):
    from app.services import hybrid_search as module
    service = HybridSearchService()
    candidates = [row(n) for n in range(6)]
    monkeypatch.setattr(service, '_dense_search', AsyncMock(return_value=candidates))
    monkeypatch.setattr(service, '_keyword_search', AsyncMock(return_value=[]))
    monkeypatch.setattr(module.reranker_service, 'rerank', AsyncMock(return_value=[
        dict(item, score=score, source='hybrid_reranked')
        for item, score in zip(candidates, [.8, .09, .02, .005, .001, 0], strict=True)]))
    enrich = AsyncMock(side_effect=lambda rows, **_: rows)
    monkeypatch.setattr(module, 'enrich_results', enrich)
    result = await service.search(query='query', top_k=5, enable_reranker=True,
        min_relevance=.01, relevance_ratio=.15)
    assert len(result) == 1 and enrich.call_args.args[0] == result
    enrich.reset_mock()
    monkeypatch.setattr(module.reranker_service, 'rerank', AsyncMock(return_value=[dict(candidates[0], score=.001)]))
    assert await service.search(query='query', enable_reranker=True, min_relevance=.01) == []
    enrich.assert_not_called()
    result = await service.search(query='query', top_k=5, enable_reranker=False, min_relevance=.9)
    assert len(result) == 5  # RRF is not calibrated relevance.


def test_rrf_weights_and_duplicate_hits():
    dense, keyword = row(1, document='dense'), row(2, document='keyword')
    result = rrf_fusion(dense_results=[dense, dense], bm25_results=[keyword], top_k=5,
                        dense_weight=1, bm25_weight=1.3)
    assert result[0]['document_id'] == 'keyword'
    assert result[1]['score'] == round(1 / 61, 8)
    assert rrf_fusion(dense_results=[dense], bm25_results=[keyword], top_k=5,
                      dense_weight=0)[0]['document_id'] == 'keyword'
    with pytest.raises(ValueError):
        rrf_fusion(dense_results=[], bm25_results=[], top_k=5, dense_weight=float('nan'))
    with pytest.raises(ValidationError):
        SearchConfig(rrf_dense_weight=0, rrf_bm25_weight=0)
    with pytest.raises(ValidationError):
        SearchConfig(enable_reranker=False, rerank_min_score=0.1)


def test_overlap_filter_retains_different_documents_and_distinct_evidence():
    text = ''.join(chr(0x4e00 + i) for i in range(200))
    rows = [row(0, content=text), row(1, content=text + '尾注'),
            row(2, document='another', content=text), row(3, content='不同证据'),
            row(4, content='短证据'), row(5, content='短证据不同')]
    kept = select_distinct(rows, top_k=5)
    assert kept == [rows[0], *rows[2:]]
    assert select_distinct(rows, top_k=3, enabled=False) == rows[:3]


def test_one_rewrite_after_low_relevance_but_none_after_timeout():
    policy = KnowledgeSearchPolicy()
    original, rewrite = {'query': '农业信息工程就业'}, {'query': '农业信息工程 智慧农业 数据工程 岗位'}
    policy.observe(original, {'references': []})
    assert policy.snapshot()['can_rewrite']
    assert policy.check(original) == 'knowledge_query_rewrite_required'
    assert policy.check(rewrite) is None
    policy.observe(rewrite, {'references': []})
    assert policy.check({'query': '第三次'}) == 'knowledge_search_exhausted'
    policy = KnowledgeSearchPolicy()
    policy.observe(original, {'error': {'code': 'local_search_timeout'}})
    assert policy.check(rewrite) == 'local_search_paused'
    assert not policy.snapshot()['can_rewrite']


def test_prefetch_caps_supplement_even_when_initial_search_found_references():
    policy = KnowledgeSearchPolicy()
    original = {'query': 'Agent 实习怎么安排'}
    supplement = {'query': 'Agent 实习 岗位要求', 'document_type': 'job_description'}
    policy.observe(original, {'references': [{'content': '职位资料'}]})
    policy.finish_prefetch(original['query'])
    assert policy.check(original, cached={'references': []}) == 'knowledge_query_rewrite_required'
    assert policy.check(supplement) is None
    policy.observe(supplement, {'references': [{'content': '项目要求'}]})
    assert policy.stopped and not policy.snapshot()['can_rewrite']
    assert policy.check({'query': 'Agent 实习 其他岗位'}) == 'knowledge_search_exhausted'


def test_wiki_only_evidence_is_found_without_enabling_empty_result_rewrite():
    policy = KnowledgeSearchPolicy()
    policy.observe({'query': '混合检索怎么评测'}, {
        'references': [],
        'wiki_pages': [{'content': '核验过的原文证据'}],
    })
    assert policy.snapshot()['status'] == 'found'
    assert not policy.snapshot()['can_rewrite']


@pytest.mark.asyncio
async def test_top_one_and_disabled_rerank_use_final_limit(monkeypatch):
    from app.services import hybrid_search as module
    service = HybridSearchService()
    search = AsyncMock(return_value=[row(n) for n in range(20)])
    monkeypatch.setattr(service, '_dense_search', search)
    monkeypatch.setattr(service, '_keyword_search', search)
    monkeypatch.setattr(module, 'enrich_results', AsyncMock(side_effect=lambda results, **_: results))
    unexpected = AsyncMock(side_effect=AssertionError('must not rerank'))
    monkeypatch.setattr(module.reranker_service, 'rerank', unexpected)
    results = await service.search(query='query', top_k=1, enable_reranker=False)
    assert len(results) == 1
    unexpected.assert_not_called()


@pytest.mark.asyncio
async def test_evaluation_preserves_explicit_weights_threshold_and_candidate_budget(monkeypatch):
    from app.evaluation import executor
    from app.evaluation.config import EvaluationConfig
    rows = [row(n, document=str(n)) for n in range(40)]
    service = executor.hybrid_search_service
    monkeypatch.setattr(service, '_dense_search', AsyncMock(return_value=rows))
    monkeypatch.setattr(service, '_keyword_search', AsyncMock(return_value=rows[::-1]))
    search = AsyncMock(wraps=service.search)
    monkeypatch.setattr(service, 'search', search)
    rerank = AsyncMock(return_value=[dict(r, score=s) for r, s in zip(rows[:3], [.7, .2, .005], strict=True)])
    monkeypatch.setattr(executor.reranker_service, 'rerank', rerank)
    config = EvaluationConfig(name='weighted', search={'candidate_k': 40, 'rrf_bm25_weight': 1.3,
        'overlap_filter': True, 'rerank_min_score': .01})
    result = await executor.rag_executor._retrieve(query='query', config=config, owner_id='owner',
        allowed_document_ids=['doc'], public_document_ids=['doc'], document_type='knowledge')
    assert len(result) == 2
    assert search.call_args.kwargs['recall_k'] == 40
    assert search.call_args.kwargs['rrf_candidate_k'] == 40
    assert search.call_args.kwargs['bm25_weight'] == 1.3
    assert search.call_args.kwargs['overlap_filter']
    assert search.call_args.kwargs['min_relevance'] == .01
    assert rerank.call_args.kwargs['top_k'] == 40
    assert config.model_dump()['search']['pipeline_version'] == 'retrieval-v2'


@pytest.mark.asyncio
async def test_evaluation_candidates_do_not_read_unused_parent_context(monkeypatch):
    from app.services import hybrid_search as module
    service=HybridSearchService()
    candidates=[row(i) for i in range(20)]
    monkeypatch.setattr(service,'_dense_search',AsyncMock(return_value=candidates))
    monkeypatch.setattr(service,'_keyword_search',AsyncMock(return_value=[]))
    hydrate=AsyncMock(side_effect=AssertionError('evaluation does not use parent windows'))
    monkeypatch.setattr(module,'enrich_results',hydrate)
    results=await service.search(query='query',top_k=20,enable_reranker=False,include_context=False)
    assert len(results)==20
    hydrate.assert_not_called()
