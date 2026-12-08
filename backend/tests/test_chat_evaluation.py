"""Single-turn evaluation must score precisely the references delivered by chat."""

import copy
import hashlib
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from pydantic import ValidationError

from app.agents.workflow import get_chat_agent_tools
from app.core.config import settings
from app.core.limits import message_cost
from app.core.models import Document, DocumentParse, DocumentSearchIndex, User
from app.core.prompts import RAG_ANSWER_SYSTEM_PROMPT
from app.evaluation import executor as module
from app.evaluation.checkpoint import EvaluationCheckpoint
from app.evaluation.config import EvaluationConfig, SearchConfig
from app.services import chunk_context
from app.services.chat_evidence import ChatEvidence
from app.services.chat_prefetch import (
    chat_retrieval_profile,
    fit_reference_message,
    merge_wiki_references,
    reference_budget,
)
from app.services.hybrid_search import hybrid_search_service
from app.services.knowledge_index import knowledge_index_service


@pytest_asyncio.fixture
async def corpus(db, monkeypatch):
    owner, publisher = uuid.uuid4(), uuid.uuid4()
    ids = [uuid.uuid4() for _ in range(4)]
    tail = "背景介绍与通用描述。" * 90 + "幂等键必须在提交结果前持久化，防止重复执行。" + "补充说明。" * 80
    body = "完成任务后提交结果。"
    parent = "背景描述。" * 100 + body + "确认消息前必须用幂等键去重。" + "后续解释。" * 100
    texts = [tail, body, "很弱的相关性", "其他用户的私密内容"]
    async with db() as session:
        session.add_all([User(id=u, username=u.hex, password_hash=uuid.uuid4().hex) for u in (owner, publisher)])
        await session.flush()
        for n, identifier in enumerate(ids):
            session.add(
                Document(
                    id=identifier,
                    owner_id=owner if n == 0 else publisher,
                    filename=f"fixture-{n}.md",
                    minio_object_key=identifier.hex,
                    document_type="knowledge",
                    status="ready",
                    visibility="public" if n in (1, 2) else "private",
                )
            )
        await session.flush()
        for n, (identifier, content) in enumerate(zip(ids, texts, strict=True)):
            child = {"content": content, "content_hash": hashlib.sha256(content.encode()).hexdigest()}
            if n == 1:
                child.update(
                    parent_id="p",
                    parent_start=parent.index(body),
                    parent_end=parent.index(body) + len(body),
                    page_start=2,
                )
            session.add(
                DocumentParse(
                    document_id=identifier,
                    pipeline_version="fixture",
                    text=content,
                    blocks=[],
                    chunks=[child],
                    parents=[{"parent_id": "p", "content": parent}] if n == 1 else [],
                )
            )
            session.add(
                DocumentSearchIndex(
                    document_id=identifier, signature=knowledge_index_service.signature(), status="ready"
                )
            )
        await session.commit()
    monkeypatch.setattr(module, "AsyncSessionLocal", db)
    monkeypatch.setattr(chunk_context, "AsyncSessionLocal", db)
    monkeypatch.setattr(settings, "KNOWLEDGE_PROVIDER", "milvus")
    monkeypatch.setattr(settings, "DOCUMENT_QUEUE_ENABLED", True)
    monkeypatch.setattr(settings, "CHAT_PREFETCH_MIN_SCORE", 0.01)
    monkeypatch.setattr(settings, "CHAT_PREFETCH_KEEP_RATIO", 0.15)
    monkeypatch.setattr(settings, "CHAT_PREFETCH_TOP_K", 4)
    monkeypatch.setattr(settings, "RERANKER_ENABLED", True)
    monkeypatch.setattr(knowledge_index_service, "prepare_search", AsyncMock(return_value=[str(i) for i in ids[:3]]))
    rows = [
        {"document_id": str(i), "document_type": "knowledge", "content": text, "score": 1 / (n + 1)}
        for n, (i, text) in enumerate(zip(ids, texts, strict=True))
    ]
    monkeypatch.setattr(hybrid_search_service, "_dense_search", AsyncMock(side_effect=lambda **_: copy.deepcopy(rows)))
    monkeypatch.setattr(hybrid_search_service, "_keyword_search", AsyncMock(return_value=[]))
    scores = {str(i): score for i, score in zip(ids, [0.8, 0.6, 0.09, 0.5], strict=True)}

    async def rank(**kwargs):
        return sorted(
            [{**r, "score": scores[r["document_id"]], "source": "hybrid_reranked"} for r in kwargs["results"]],
            key=lambda r: r["score"],
            reverse=True,
        )

    monkeypatch.setattr(module.reranker_service, "rerank", rank)
    return {
        "owner_id": str(owner),
        "allowed_document_ids": [str(i) for i in ids[:3]],
        "public_document_ids": [str(i) for i in ids[1:3]],
        "document_type": "knowledge",
        "query": "如何用幂等键防止重复执行，并确认消息？",
    }, ids


@pytest.mark.asyncio
async def test_chat_tool_and_evaluation_deliver_identical_contiguous_snippets(corpus):
    args, ids = corpus
    config = EvaluationConfig(name="chat", search=chat_retrieval_profile())
    bundle = await module.rag_executor._retrieve_bundle(config=config, **args)
    evidence = ChatEvidence()
    evidence.defer_references = True
    evidence.gateway = SimpleNamespace(halted=False, remaining_web=0, scope_type="chat", register=lambda tool, **_: tool)
    tools = get_chat_agent_tools(owner_id=args["owner_id"], evidence=evidence)
    tool = next(t for t in tools if t.name == "search_career_knowledge")
    raw = json.loads(await tool.ainvoke({"query": args["query"], "document_type": "knowledge"}))
    payload, rows = fit_reference_message(
        args["query"], raw["references"], evidence, max_bytes=reference_budget(bundle["system_prompt"])
    )
    assert bundle["reference_payload"] == payload
    assert bundle["contexts"] == [r["content"] for r in rows]
    assert len(rows) == 2 and all(len(r["content"]) <= 600 for r in rows)
    assert "幂等键必须在提交结果前持久化" in rows[0]["content"]
    assert "确认消息前必须用幂等键去重" in rows[1]["content"]
    assert "page_start" not in rows[1]["chunk_metadata"]
    assert all(r["document_id"] not in (str(ids[2]), str(ids[3])) for r in rows)
    assert bundle["context_delivery"]["sources"] == evidence.sources


@pytest.mark.asyncio
async def test_prefix_baseline_and_query_window_have_different_real_model_inputs(corpus):
    args, _ = corpus
    received = []

    async def generate(*, messages, **_):
        received.append(messages)
        return "仅根据参考资料回答。"

    from pytest import MonkeyPatch

    with MonkeyPatch.context() as patch:
        patch.setattr(module.evaluation_llm, "chat", generate)
        results = []
        for window in ("prefix", "query"):
            profile = {**chat_retrieval_profile(), "reference_window": window}
            results.append(
                await module.rag_executor.execute(config=EvaluationConfig(name=window, search=profile), **args)
            )
    for messages, result in zip(received, results, strict=True):
        assert messages[0]["content"] == RAG_ANSWER_SYSTEM_PROMPT
        supplied = json.loads(messages[1]["content"])["contexts"]
        assert [r["text"] for r in supplied] == result["contexts"]
        assert all(len(r["text"]) <= 600 for r in supplied)
        assert len(messages[1]["content"].encode()) <= result["context_delivery"]["budget_bytes"]
    assert "幂等键必须在提交结果前持久化" not in results[0]["contexts"][0]
    assert "幂等键必须在提交结果前持久化" in results[1]["contexts"][0]


@pytest.mark.asyncio
async def test_relative_filter_changes_contexts_and_all_weak_can_return_empty(corpus, monkeypatch):
    args, _ = corpus
    on = await module.rag_executor._retrieve_bundle(
        config=EvaluationConfig(name="on", search=chat_retrieval_profile()), **args
    )
    off = await module.rag_executor._retrieve_bundle(
        config=EvaluationConfig(
            name="off", search={**chat_retrieval_profile(), "rerank_min_score": 0, "rerank_keep_ratio": 0}
        ),
        **args,
    )
    assert len(on["contexts"]) == 2 and len(off["contexts"]) == 3
    monkeypatch.setattr(module.reranker_service, "rerank", AsyncMock(return_value=[]))
    empty = await module.rag_executor._retrieve_bundle(
        config=EvaluationConfig(name="empty", search=chat_retrieval_profile()), **args
    )
    assert empty["contexts"] == [] and empty["reference_payload"] == args["query"]
    generate = AsyncMock()
    monkeypatch.setattr(module.evaluation_llm, "chat", generate)
    result = await module.rag_executor.execute(
        config=EvaluationConfig(name="empty", search=chat_retrieval_profile()), **args
    )
    assert result["contexts"] == [] and result["context_delivery"]["reference_count"] == 0
    generate.assert_not_called()


@pytest.mark.asyncio
async def test_resume_reuses_exact_delivery_and_checks_current_document_access(corpus, db, monkeypatch, tmp_path):
    args, ids = corpus
    config = EvaluationConfig(name="resume", search=chat_retrieval_profile())
    progress = EvaluationCheckpoint(tmp_path / "progress.json", {"version": "test"}).case(config.model_dump(), {})
    generate = AsyncMock(side_effect=[TimeoutError("simulated model timeout"), "完成"])
    monkeypatch.setattr(module.evaluation_llm, "chat", generate)
    with pytest.raises(TimeoutError):
        await module.rag_executor.execute(config=config, progress=progress, **args)
    payload = progress.get("retrieval_bundle")["reference_payload"]
    monkeypatch.setattr(module.rag_executor, "_retrieve_rows", AsyncMock(side_effect=AssertionError("must reuse")))
    result = await module.rag_executor.execute(config=config, progress=progress, **args)
    assert result["contexts"] == [r["content"] for r in json.loads(payload)["references"]]
    async with db() as session:
        (await session.get(Document, ids[1])).visibility = "private"
        await session.commit()
    with pytest.raises(ValueError, match="权限或索引"):
        await module.rag_executor.execute(config=config, progress=progress, **args)
    assert generate.await_count == 2


@pytest.mark.asyncio
async def test_chat_eval_respects_complete_utf8_envelope_under_tight_budget(corpus, monkeypatch):
    args, _ = corpus
    config = EvaluationConfig(name="budget", search=chat_retrieval_profile())
    first = await module.rag_executor._retrieve_bundle(config=config, **args)
    monkeypatch.setattr(settings, "CHAT_CONTEXT_BUDGET", message_cost({"content": first["system_prompt"]}) + 32 + 900)
    result = await module.rag_executor._retrieve_bundle(config=config, **args)
    payload = json.loads(result["reference_payload"])
    assert len(result["reference_payload"].encode()) <= 900
    assert result["contexts"] == [row["content"] for row in payload["references"]]
    for text, source in zip(result["contexts"], result["context_delivery"]["sources"], strict=True):
        assert len(text) <= 600 and source["content_sha256"] == hashlib.sha256(text.encode()).hexdigest()


def test_report_displays_actual_contexts_with_html_escaped():
    from app.evaluation.report import ReportGenerator, _safe_text

    conf = EvaluationConfig(name="chat", search=chat_retrieval_profile()).model_dump()
    report = {
        "configs": [
            {
                "name": "chat",
                "config": conf,
                "summary": {"success": 1, "failure": 0},
                "results": [
                    {
                        "status": "success",
                        "query": "问题",
                        "contexts": ["<script>bad()</script>"],
                        "context_delivery": {"mode": "chat", "keep_ratio": 0.15},
                    }
                ],
            }
        ]
    }
    html = ReportGenerator()._render_detailed_results(_safe_text(report))
    assert "实际送入生成与评分的参考片段" in html
    assert "<script>bad()" not in html and "&lt;script&gt;" in html


def test_merge_wiki_references_keeps_distinct_passages_and_topic_link():
    first = '线程共享所属进程的代码段、堆和全局变量，但寄存器和线程局部存储为各线程私有。'
    second = '多进程消息通常要经过边界复制或序列化，适用场景和通信成本需单独衡量。'
    meta = {'wiki_slug': 'process-thread', 'wiki_title': '进程和线程', 'source_filename': '进程线程.md'}
    raw = [
        {'document_id': 'one', 'content': f'章节：线程资源\n{first}', 'source': 'hybrid_reranked'},
        {'document_id': 'one', 'content': second, 'source': 'hybrid_reranked'},
    ]
    duplicate = {'document_id': 'one', 'content': first, 'source': 'public_wiki', 'chunk_metadata': meta}
    different_file = {**duplicate, 'document_id': 'two'}
    different_passage = {**duplicate, 'content': '进程池适合可以分割为独立任务的纯计算工作负载。'}
    merged, wiki_only = merge_wiki_references(raw, [duplicate, different_file, different_passage])
    assert merged == [{**raw[0], 'chunk_metadata': meta}, raw[1]]
    assert 'chunk_metadata' not in raw[0]
    assert wiki_only == [different_file, different_passage]
    evidence = ChatEvidence()
    _, fitted = fit_reference_message('进程和线程有什么区别？', merged + wiki_only, evidence, max_bytes=4000)
    assert len(fitted) == 4 and all(row['content'] != first for row in fitted[:2])
    assert evidence.sources[0]['wiki_slug'] == 'process-thread'


def test_all_strategies_can_share_reference_processing_but_not_rerank_cutoffs():
    for mode in ('bm25', 'dense', 'hybrid'):
        assert SearchConfig(context_mode='chat', search_mode=mode, enable_reranker=False).context_mode == 'chat'
        with pytest.raises(ValidationError):
            SearchConfig(context_mode='chat', search_mode=mode, enable_reranker=False, rerank_min_score=.01)
    with pytest.raises(ValidationError):
        SearchConfig(enable_reranker=False, rerank_keep_ratio=0.15)


@pytest.mark.asyncio
async def test_all_four_ablations_share_windows_and_keep_negative_bm25_scores(corpus, monkeypatch):
    args, _ = corpus
    raw = await hybrid_search_service._dense_search()
    bm25 = [{**row, 'score': -.3-n*.2, 'source': 'bm25'} for n, row in enumerate(raw)]
    monkeypatch.setattr(module.bm25_service, 'search', AsyncMock(return_value=bm25))
    monkeypatch.setattr(module.rag_executor, '_dense_search', AsyncMock(return_value=copy.deepcopy(raw)))
    rank = AsyncMock(side_effect=module.reranker_service.rerank)
    monkeypatch.setattr(module.reranker_service, 'rerank', rank)
    profile = {**chat_retrieval_profile(), 'rerank_min_score': None, 'rerank_keep_ratio': 0,
        'top_k': 4, 'reranker_top_k': 4}
    contexts = []
    for mode, rerank in [('bm25', False), ('dense', False), ('hybrid', False), ('hybrid', True)]:
        config = EvaluationConfig(name=mode+str(rerank), search={**profile, 'search_mode': mode,
            'enable_reranker': rerank})
        bundle = await module.rag_executor._retrieve_bundle(config=config, **args)
        assert len(bundle['contexts']) == 3  # Foreign private document is never supplied.
        assert all(len(text) <= 600 for text in bundle['contexts'])
        assert '幂等键必须在提交结果前持久化' in bundle['contexts'][0]
        assert '确认消息前必须用幂等键去重' in bundle['contexts'][1]
        if mode == 'bm25':
            assert all(row['score'] < 0 for row in bundle['reference_rows'])
        contexts.append(bundle['contexts'])
    assert all(rows == contexts[0] for rows in contexts)
    assert rank.await_count == 1
    assert module.bm25_service.search.call_args.kwargs['top_k'] == profile['candidate_k']
    assert module.rag_executor._dense_search.call_args.kwargs['top_k'] == profile['candidate_k']
