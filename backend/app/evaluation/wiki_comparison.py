"""Shared retrieval, streaming and citation scoring for Wiki comparisons."""
from __future__ import annotations

import asyncio
import re
import statistics
import time
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import select

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.models import PublicWikiPage
from app.core.prompts import CHAT_SYSTEM_PROMPT, prompt_data
from app.evaluation.llm import evaluation_llm
from app.services.bailian import bailian_service
from app.services.chat_evidence import ChatEvidence
from app.services.chat_prefetch import (
    fit_reference_message,
    limit_wiki_references,
    merge_wiki_references,
    reference_budget,
    select_chat_references,
    window_reference,
)
from app.services.chunk_context import enrich_results
from app.services.execution_manifest import fingerprint
from app.services.knowledge_index import knowledge_index_service
from app.services.knowledge_service import fit_content_budget
from app.services.public_wiki import public_wiki_service
from app.services.retrieval_access import readable_results
from app.services.tool_gateway import normalize


def shingles(text):
    normalized = ''.join(text.casefold().split())
    return {normalized[i:i + 8] for i in range(len(normalized) - 7)}


ANSWER_TOKEN_CAP = 1024
CITATION = re.compile(r'\[S?([1-9]\d*)\]')
SYSTEM_PROMPT = CHAT_SYSTEM_PROMPT + ('\n本次仅依据用户消息 JSON 中提供的原文证据简洁作答，'
    '正文控制在 350 字以内。不使用网络或外部工具。每项有证据支持的事实就近标注 [编号]，证据缺失时直接说明。')
JUDGE_PROMPT = ('你是引用核对员。分别核对 A、B 两份回答。对每个提供的引用 ID 给出布尔值。'
    '只有该 ID 所标注的具体事实均可由该 ID 对应摘录直接支持时才为 true；'
    '其他摘录、外部知识和答题正确性不能代替这条引用本身的证据。'
    '同一 ID 出现多次要逐处核对。每个已知引用 ID 恰好输出一次。')


class CitationJudgment(BaseModel):
    a: dict[str, bool]
    b: dict[str, bool]


class BenchmarkError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class PassageMatch:
    """Use the reference source hash and substantial shared 8-character spans."""
    def __init__(self, document_id, passages, alternatives=()):
        self.document_id = document_id
        self.passages = [shingles(text) for text in passages]
        self.alternatives = [(identifier, ''.join(text.split())) for identifier, text in alternatives]

    @classmethod
    def from_case(cls, case, source_ids):
        return cls(source_ids[case.metadata['source_sha256']], case.reference_contexts,
                   [(source_ids[item.source_sha256], item.passage) for item in case.alternative_evidence])

    def __call__(self, row):
        identifier = str(row['document_id'])
        if any(identifier == target and passage in ''.join(row['content'].split())
               for target, passage in self.alternatives):
            return True
        if identifier != self.document_id:
            return False
        actual = shingles(row['content'])
        return any(len(expected & actual) >= max(12, .5 * min(len(expected), len(actual)))
                   for expected in self.passages)


async def wiki_digest(scope):
    async with AsyncSessionLocal() as session:
        rows = (await session.execute(select(
            PublicWikiPage.slug, PublicWikiPage.version, PublicWikiPage.title, PublicWikiPage.category,
            PublicWikiPage.summary, PublicWikiPage.paragraph_sources, PublicWikiPage.source_doc_ids,
            PublicWikiPage.needs_rebuild, PublicWikiPage.redirect_slug,
        ).order_by(PublicWikiPage.slug))).all()
    return fingerprint({'wiki': [list(row) for row in rows], 'corpus': scope.corpus_documents})


async def raw_context(executor, scope, config, question):
    query = question.query
    allowed = list(scope.public_document_ids)
    rows = await executor._retrieve_rows(query=query, config=config, owner_id=scope.owner_id,
        allowed_document_ids=allowed, public_document_ids=allowed, document_type=question.document_type)
    rows = await enrich_results(rows, owner_id=scope.owner_id) if rows else []
    async with AsyncSessionLocal() as session:
        rows = await readable_results(session, UUID(scope.owner_id), rows,
            allowed_document_ids=allowed, document_type=question.document_type,
            index_signature=knowledge_index_service.signature())
    rows = fit_content_budget(rows, settings.KNOWLEDGE_TOTAL_CONTENT_CHARS)
    search = config.search
    selected = select_chat_references(rows, min_score=search.rerank_min_score or 0,
        keep_ratio=search.rerank_keep_ratio, top_k=search.top_k)
    return [window_reference(row, query) for row in selected]


async def wiki_context(scope, query, original=()):
    async with AsyncSessionLocal() as session:
        rows = await public_wiki_service.search_wiki_context(session, query, max_pages=2,
            allowed_document_ids=scope.public_document_ids, original=original)
    allowed = set(scope.public_document_ids)
    return [row for row in rows if row['document_id'] in allowed]


async def answer(question, raw, wiki, raw_seconds, wiki_seconds, expected, *, stream_limit=90,
                 use_tool_envelope=True, max_references=None):
    started = time.perf_counter()
    all_rows, supplemental = merge_wiki_references(raw, wiki)
    merged_wiki_hits = len(wiki) - len(supplemental)
    if max_references is not None:
        all_rows, supplemental = limit_wiki_references(all_rows, supplemental, limit=max_references)
    if use_tool_envelope:
        normalized = normalize('search_career_knowledge', {'references': all_rows, 'wiki_pages': supplemental})
        if normalized.get('error'):
            raise BenchmarkError('tool_result_budget')
        all_rows, supplemental = normalized['references'], normalized['wiki_pages']
    evidence = ChatEvidence()
    prompt, fitted = fit_reference_message(question.query, all_rows + supplemental, evidence,
                                           max_bytes=reference_budget(SYSTEM_PROMPT))
    pieces = []
    first = None
    reasons = []
    async with asyncio.timeout(stream_limit):
        async for chunk in bailian_service.stream_messages(messages=[
            {'role': 'system', 'content': SYSTEM_PROMPT}, {'role': 'user', 'content': prompt},
        ], model=settings.chat_model, temperature=0, max_output_tokens=ANSWER_TOKEN_CAP, on_finish=reasons.append):
            if first is None and chunk.strip():
                first = time.perf_counter() - started
            pieces.append(chunk)
    if first is None or reasons != ['stop']:
        raise BenchmarkError('output_truncated' if reasons == ['length'] else 'stream_incomplete')
    content = ''.join(pieces)
    # Ignore literal code examples and match the chat's actual citation IDs.
    prose = re.sub(r'```[\s\S]*?```|`[^`\n]*`', '', content)
    cited = list(dict.fromkeys(CITATION.findall(prose)))
    refs = {row['citation_id']: row for row in fitted}
    return {'answer': content, 'sources': evidence.sources, 'cited_ids': cited,
        'evidence_hit': any(expected(row) for row in fitted),
        'reference_count': len(fitted), 'wiki_hits': len(wiki), 'merged_wiki_hits': merged_wiki_hits,
        'cited_gold_evidence': any(cid in refs and expected(refs[cid]) for cid in cited),
        'ttft_ms': round((raw_seconds + wiki_seconds + first) * 1000, 2),
        'raw_ms': round(raw_seconds * 1000, 2), 'wiki_ms': round(wiki_seconds * 1000, 2)}


def judge_input(item):
    ids = set(item['cited_ids'])
    return {'answer': item['answer'], 'citations': {row['citation_id']: row['excerpt']
        for row in item['sources'] if row['citation_id'] in ids}}


async def score_citations(left, right):
    a, b = (judge_input(item) if item else {'answer': '', 'citations': {}} for item in (left, right))
    if not a['citations'] and not b['citations']:
        return {}, {}
    result = await evaluation_llm.structured_chat(system_prompt=JUDGE_PROMPT,
        user_prompt=prompt_data(a=a, b=b), response_model=CitationJudgment,
        max_output_tokens=360, schema_attempts=2, enable_thinking=False)
    if set(result.a) != a['citations'].keys() or set(result.b) != b['citations'].keys():
        raise BenchmarkError('judge_citation_ids_mismatch')
    return result.a, result.b


def comparison_metrics(configs):
    cases = list(zip(*(config['results'] for config in configs), strict=True))
    pairs = [pair for pair in cases if all(item.get('status') == 'success' for item in pair)]
    groups = []
    for index, config in enumerate(configs):
        measured = [pair[index]['wiki_comparison'] for pair in pairs]
        times = sorted(item['ttft_ms'] for item in measured)
        p95 = None
        if times:
            rank = .95 * (len(times) - 1)
            low = int(rank)
            p95 = times[low] + (rank - low) * (times[min(low + 1, len(times) - 1)] - times[low])
        groups.append({'name': config['name'], 'evidence_hits': sum(item['evidence_hit'] for item in measured),
            'supported': sum(sum(item['citation_support'].values()) for item in measured),
            'cited': sum(len(item['cited_ids']) for item in measured),
            'p50_ms': statistics.median(times) if times else None, 'p95_ms': p95,
            'wiki_queries': sum(item.get('wiki_ms', 0) > 0 for item in measured),
            'merged_wiki_hits': sum(item['merged_wiki_hits'] for item in measured)})
    return {'groups': groups, 'paired_cases': len(pairs), 'total_cases': len(cases),
        'gained_evidence': [variant.get('case_id') for raw, variant in pairs
                            if not raw['wiki_comparison']['evidence_hit'] and variant['wiki_comparison']['evidence_hit']],
        'lost_evidence': [raw.get('case_id') for raw, variant in pairs
                          if raw['wiki_comparison']['evidence_hit'] and not variant['wiki_comparison']['evidence_hit']],
        'missed_by_both': [{key: raw.get(key) for key in ('case_id', 'query', 'source_article')}
                           for raw, wiki in pairs if not (raw['wiki_comparison']['evidence_hit'] or
                                                        wiki['wiki_comparison']['evidence_hit'])]}
