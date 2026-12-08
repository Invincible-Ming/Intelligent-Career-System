"""共享知识库轻量 LLM Wiki 编译、Lint、RBAC 接口与对话融合单元测试（全离线可运行）。"""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.database import get_db
from app.core.limits import operation_timeout
from app.core.models import (
    Document,
    DocumentParse,
    PublicWikiCompileControl,
    PublicWikiIngestion,
    PublicWikiLog,
    PublicWikiPage,
)
from app.main import app
from app.security.auth import get_current_user, operation_user
from app.services import wiki_compile_queue
from app.services.bailian import bailian_service, clean_json
from app.services.chat_evidence import ChatEvidence
from app.services.chat_prefetch import limit_wiki_references
from app.services.milvus_service import milvus_service
from app.services.public_wiki import (
    CompiledWikiPageDraft,
    WikiIngestPlan,
    WikiLintPlan,
    WikiLintSemanticFinding,
    compute_source_hash,
    extract_wiki_links,
    normalize_slug,
    normalize_wiki_references,
    public_wiki_service,
)


class _FakeResult:
    def __init__(self, rows):
        self._rows = list(rows)

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None

    def scalar_one(self):
        assert len(self._rows) == 1
        return self._rows[0]


class FakeWikiSession:
    """In-memory SQLAlchemy-like session for deterministic offline unit tests."""

    def __init__(self):
        self.docs: dict[uuid.UUID, Document] = {}
        self.parses: dict[uuid.UUID, DocumentParse] = {}
        self.pages: dict[str, PublicWikiPage] = {}
        self.ingestions: dict[uuid.UUID, PublicWikiIngestion] = {}
        self.logs: list[PublicWikiLog] = []
        self.control: PublicWikiCompileControl | None = None
        self.committed = 0
        self.rolled_back = 0
        self.quote_queries = 0

    def add(self, obj):
        if isinstance(obj, PublicWikiPage):
            obj.updated_at = datetime.now(UTC)
            obj.created_at = obj.created_at or obj.updated_at
            self.pages[obj.slug] = obj
        elif isinstance(obj, PublicWikiIngestion):
            obj.updated_at = datetime.now(UTC)
            self.ingestions[obj.document_id] = obj
        elif isinstance(obj, PublicWikiLog):
            obj.id = obj.id or uuid.uuid4()
            obj.created_at = obj.created_at or datetime.now(UTC)
            self.logs.append(obj)

    async def flush(self):
        return None

    async def commit(self):
        self.committed += 1

    async def rollback(self):
        self.rolled_back += 1

    async def get(self, model, key, **kwargs):
        if model is Document:
            return self.docs.get(key)
        if model is DocumentParse:
            return self.parses.get(key)
        if model is PublicWikiPage:
            return self.pages.get(key)
        if model is PublicWikiIngestion:
            return self.ingestions.get(key)
        if model is PublicWikiCompileControl:
            return self.control
        return None

    async def scalar(self, stmt):
        sql = str(stmt)
        if "strpos" in sql:
            params = list(stmt.compile().params.values())
            return next((key for key, parse in self.parses.items() if key in params and
                         self.docs[key].visibility == "public" and
                         any(isinstance(value, str) and len(value) >= 12 and value in parse.text for value in params)), None)
        if "FROM public_wiki_logs" in sql and "count(" in sql.lower():
            rows = self.logs
            if "compile_failed" in sql:
                rows = [log for log in rows if log.action != "compile_failed"]
            return len(rows)
        if "FROM document_parses" in sql:
            for param in stmt.compile().params.values():
                if param in self.parses:
                    return self.parses[param].text
        return None

    async def scalars(self, stmt):
        return (await self.execute(stmt)).scalars()

    async def execute(self, stmt):
        sql = str(stmt)
        if 'wiki_quotes' in sql:
            self.quote_queries += 1
            params = [value for key, value in stmt.compile().params.items() if key.startswith('param_')]
            rows = []
            for index, doc_id in enumerate(params):
                if not isinstance(doc_id, uuid.UUID):
                    continue
                position, quote = params[index - 1], params[index + 1]
                doc = self.docs.get(doc_id)
                parse = self.parses.get(doc_id)
                if doc and doc.visibility == 'public' and parse and quote in parse.text:
                    start = max(0, parse.text.index(quote) - (600 - len(quote)) // 2)
                    rows.append((position, parse.text[start:start + 600]))
            return _FakeResult(rows)
        if "clock_timestamp" in sql:
            return _FakeResult([datetime.now(UTC)])
        if "INSERT INTO public_wiki_compile_control" in sql:
            if self.control is None:
                self.control = PublicWikiCompileControl(id=1, batch={})
            return _FakeResult([])
        if "INSERT INTO public_wiki_ingestions" in sql:
            params = stmt.compile().params
            doc_id = params["document_id"]
            if doc_id not in self.ingestions:
                self.add(
                    PublicWikiIngestion(
                        document_id=doc_id,
                        source_hash=params["source_hash"],
                        status=params["status"],
                        auto_queued=params.get("auto_queued", False),
                        attempts=params["attempts"],
                        affected_slugs=list(params["affected_slugs"]),
                    )
                )
            return _FakeResult([])
        if "FROM public_wiki_logs" in sql and "count(" in sql.lower():
            rows = self.logs
            if "compile_failed" in sql:
                rows = [log for log in rows if log.action != "compile_failed"]
            return len(rows)
        if "FROM document_parses" in sql:
            return _FakeResult([(doc_id, parse.text) for doc_id, parse in self.parses.items()])
        if "FROM documents" in sql and "JOIN" not in sql:
            ready_public = [
                d
                for d in self.docs.values()
                if d.visibility == "public" and d.document_type == "knowledge" and d.status == "ready"
            ]
            if sql.startswith("SELECT documents.id, documents.filename, documents.status"):
                return _FakeResult([
                    (doc.id, doc.filename, doc.status, doc.processing_stage, doc.chunk_count)
                    for doc in ready_public
                ])
            if sql.startswith("SELECT documents.id, documents.filename"):
                return _FakeResult([(doc.id, doc.filename) for doc in ready_public])
            return _FakeResult(ready_public)
        if "FROM public_wiki_ingestions" in sql:
            rows = [
                row
                for doc_id, row in self.ingestions.items()
                if doc_id in self.docs
                and self.docs[doc_id].visibility == "public"
                and self.docs[doc_id].document_type == "knowledge"
                and self.docs[doc_id].status == "ready"
            ]
            if "GROUP BY" in sql and "count(" in sql.lower():
                counts: dict[str, int] = {}
                for row in rows:
                    counts[row.status] = counts.get(row.status, 0) + 1
                return _FakeResult(list(counts.items()))
            if "documents.filename" in sql:
                priority = {"failed": 0, "processing": 1, "pending": 2}
                ordered = sorted(
                    rows,
                    key=lambda row: (priority.get(row.status, 3), -(row.updated_at.timestamp() if row.updated_at else 0.0)),
                )
                return _FakeResult([(row, self.docs[row.document_id].filename) for row in ordered[:100]])
            if "public_wiki_ingestions.status != " in sql:
                return _FakeResult([row.document_id for row in rows if row.status != "compiled"])
            if "public_wiki_ingestions.status IN" in sql:
                if "processing" in sql:
                    return _FakeResult([row.document_id for row in rows if row.status in ("pending", "processing")])
                return _FakeResult([row.document_id for row in rows if row.status in ("pending", "failed")])
            if "SELECT public_wiki_ingestions.document_id\n" in sql or (
                "documents.filename" not in sql and "source_hash" not in sql
            ):
                if "WHERE documents.visibility" in sql and "public_wiki_ingestions.status" in sql:
                    return _FakeResult([row.document_id for row in rows if row.status != "compiled"])
            return _FakeResult(rows)
        if "FROM public_wiki_pages" in sql:
            if sql.startswith("SELECT public_wiki_pages.slug, public_wiki_pages.redirect_slug "):
                return _FakeResult([(p.slug, p.redirect_slug) for p in self.pages.values() if p.redirect_slug])
            if sql.startswith("SELECT public_wiki_pages.slug \n") or sql.startswith("SELECT public_wiki_pages.slug FROM "):
                params = stmt.compile().params
                pattern = str(next((v for v in params.values() if isinstance(v, str) and v.startswith("%")), "")).strip("%")
                needle = pattern.replace("\\%", "%").replace("\\_", "_").replace("\\\\", "\\").casefold()
                return _FakeResult([
                    p.slug for p in self.pages.values()
                    if not p.needs_rebuild and (
                        not needle or needle in f"{p.slug} {p.title} {p.category} {p.summary} {p.content_md}".casefold()
                    )
                ])
            return _FakeResult(list(self.pages.values()))
        if "FROM public_wiki_logs" in sql:
            return _FakeResult(sorted(self.logs, key=lambda x: x.created_at, reverse=True))
        return _FakeResult([])


class _StubLLM:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def structured_chat(self, **kwargs):
        self.calls.append(kwargs)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture(autouse=True)
def offline_wiki_vectors(monkeypatch):
    async def embed_query(_query):
        return [1.0]

    async def no_dense_results(**_kwargs):
        return []

    monkeypatch.setattr(bailian_service, 'embed_query', embed_query)
    monkeypatch.setattr(milvus_service, 'search', no_dense_results)


@pytest.mark.asyncio
async def test_wiki_semantic_search_checks_current_original_quotes_in_one_query(monkeypatch):
    session = FakeWikiSession()
    evidence = [
        ('live', '拉普拉斯平滑是给计数加伪计数，避免零概率。', '段落上下文'),
        ('stale', '向量里还保留了这段已被替换的旧原文。', '更新后的正文已经没有这句话'),
    ]
    dense = []
    for slug, quote, prefix in evidence:
        identifier = uuid.uuid4()
        text = prefix + '\n' + quote if slug == 'live' else prefix
        doc, parse = _make_doc(identifier, f'{slug}.md', text)
        session.docs[identifier], session.parses[identifier] = doc, parse
        session.add(PublicWikiPage(slug=slug, title=slug, summary='', content_md='', category='基础',
            source_doc_ids=[str(identifier)], needs_rebuild=False,
            paragraph_sources=[{'paragraph_index': 1, 'document_id': str(identifier), 'quote': quote}]))
        dense.append({'document_id': str(identifier), 'content': quote, 'score': .6})

    async def search(**kwargs):
        assert set(kwargs['allowed_document_ids']) == {row['document_id'] for row in dense}
        return dense

    monkeypatch.setattr(milvus_service, 'search', search)
    monkeypatch.setattr(settings, 'RERANKER_ENABLED', False)
    results = await public_wiki_service.search_wiki_context(session, '概率整个被归零怎么处理')
    assert session.quote_queries == 1
    assert [row['wiki_slug'] for row in results] == ['live']
    assert results[0]['content'] == session.parses[uuid.UUID(dense[0]['document_id'])].text


def test_wiki_evidence_fills_empty_slots_and_replaces_at_most_one_full_slot():
    raw = [{'content': str(index)} for index in range(4)]
    wiki = [{'content': 'wiki 1'}, {'content': 'wiki 2'}]
    assert limit_wiki_references(raw, wiki, limit=4) == (raw[:3], wiki[:1])
    assert limit_wiki_references(raw[:2], wiki, limit=4) == (raw[:2], wiki)
    assert limit_wiki_references(raw, [], limit=4) == (raw, [])


def _make_doc(doc_id: uuid.UUID, filename: str, text: str, *, visibility: str = "public") -> tuple[Document, DocumentParse]:
    owner_id = uuid.uuid4()
    doc = Document(
        id=doc_id,
        owner_id=owner_id,
        visibility=visibility,
        document_type="knowledge",
        filename=filename,
        minio_object_key=f"k/{doc_id}.md",
        status="ready",
        processing_stage="completed",
        chunk_count=3,
        created_at=datetime.now(UTC),
    )
    parse = DocumentParse(
        document_id=doc_id,
        pipeline_version="v1",
        text=text,
        blocks=[],
        chunks=[text],
        parents=[],
        chunking_config={},
    )
    return doc, parse


@pytest.mark.parametrize('wrapper', ['{}', '以下是结果：\n```json\n{}\n```\n整理完成。', '前言 [已处理]\n{}\n整理完成。'])
def test_wiki_json_preserves_fences_inside_markdown(wrapper):
    markdown = '# 示例\n\n```python\nstate = {"step": 1}\n```\n'
    payload = json.dumps({'pages': [{'slug': 'example', 'title': '示例', 'summary': '摘要',
                                    'content_md': markdown}], 'log_summary': '测试'})
    assert WikiIngestPlan.model_validate_json(clean_json(wrapper.format(payload))).pages[0].content_md == markdown


@pytest.mark.asyncio
async def test_catalog_repair_keeps_archives_links_and_grounded_paragraphs(db):
    from app.core.models import User
    from app.services.wiki_maintenance import repair_catalog

    owner, first_id, second_id = (uuid.uuid4() for _ in range(3))
    first = 'Agent 运行时通过工具授权和执行预算限制工具调用。'
    second = 'Agent 运行时使用明确的终止条件和可观测性追踪每次执行。'
    async with db() as session:
        session.add(User(id=owner, username=owner.hex[:16], password_hash=uuid.uuid4().hex, is_admin=True))
        await session.flush()
        for doc_id, quote in ((first_id, first), (second_id, second)):
            doc, parse = _make_doc(doc_id, f'{doc_id}.md', quote)
            doc.owner_id = owner
            session.add(doc)
            await session.flush()
            session.add(parse)
        for slug, title, doc_id, quote in (
            ('main', 'Agent 运行时', first_id, first), ('other-id', 'Ａｇｅｎｔ　运行时', second_id, second),
        ):
            session.add(PublicWikiPage(slug=slug, title=title, content_md=quote, source_doc_ids=[str(doc_id)],
                paragraph_sources=[{'paragraph_index': 1, 'document_id': str(doc_id), 'quote': quote}]))
        session.add(PublicWikiPage(slug='guide', title='入口指南',
            content_md='看 [[other-id|运行时]]、[[old-link|示例]] 和 [[missing-topic|待补主题]]。',
            links=['other-id', 'old-link', 'missing-topic'], source_doc_ids=[str(first_id)]))
        await session.commit()

    async with db() as session:
        lint = await public_wiki_service.lint_wiki(session, use_llm=False)
        assert lint['duplicate_titles'] == {'main': ['main', 'other-id']}
        assert lint['missing_paragraph_evidence'] == ['guide']
        await session.commit()
        result = await repair_catalog(session, merges={'main': ['other-id']}, link_targets={'old-link': 'main'}, actor_id=owner)
        assert result['repaired_links'] == 1 and result['unwrapped_links'] == 1
        assert result['merges'][0]['paragraph_evidence'] == 2
        await session.commit()

    async with db() as session:
        alias = await session.get(PublicWikiPage, 'other-id')
        assert (alias.content_md, alias.redirect_slug) == (second, 'main')
        page = await public_wiki_service.get_page(session, 'other-id')
        assert page['slug'] == 'main' and set(page['source_doc_ids']) == {str(first_id), str(second_id)}
        assert second in page['content_md'] and [row['slug'] for row in page['backlinks']] == ['guide']
        main = await session.get(PublicWikiPage, 'main')
        assert [item['paragraph_index'] for item in main.paragraph_sources] == [1, 3]
        guide = await session.get(PublicWikiPage, 'guide')
        assert guide.links == ['main'] and '待补主题' in guide.content_md and 'missing-topic' not in guide.content_md
        index = await public_wiki_service.get_index(session)
        assert {row['slug'] for row in index['pages']} == {'main', 'guide'}
        assert index['stats']['broken_links'] == 0


def test_slug_and_link_helpers():
    assert normalize_slug("LLM Agent_RAG Guide!") == "llm-agent-rag-guide"
    assert normalize_slug("中文标题", fallback_seed="doc-1").startswith("topic-")
    links = extract_wiki_links(
        "参见 [[rag-eval|RAG 评测]] 与 [提示词](#wiki:prompt-cache) 以及 [[self-page]].",
        ["RAG_Eval", "graph-rag"],
        self_slug="self-page",
    )
    assert links == ["rag-eval", "graph-rag", "prompt-cache"]
    body, normalized, removed = normalize_wiki_references(
        "参见 [[gone|待补主题]]、[[old|旧入口]] 和 [提示词](#wiki:prompt-cache)。",
        ["gone", "old", "prompt-cache"], self_slug="source",
        visible_slugs={"source", "canonical", "prompt-cache"}, redirects={"old": "canonical"},
    )
    assert body == "参见 待补主题、[[canonical|旧入口]] 和 [提示词](#wiki:prompt-cache)。"
    assert normalized == ["canonical", "prompt-cache"] and removed == 1
    assert compute_source_hash("a.md", " hello ") == compute_source_hash("a.md", "hello")
    assert operation_timeout("/api/knowledge/wiki/compile") == settings.KNOWLEDGE_INDEX_TIMEOUT
    assert operation_timeout("/api/knowledge/wiki/lint") == settings.KNOWLEDGE_INDEX_TIMEOUT


@pytest.mark.asyncio
async def test_incremental_compile_filters_sources_merges_and_skips_unchanged():
    session = FakeWikiSession()
    doc1_id = uuid.uuid4()
    doc2_id = uuid.uuid4()
    fake_hallucinated_id = str(uuid.uuid4())
    doc1, parse1 = _make_doc(doc1_id, "RAG架构指南.md", "Hybrid RAG 结合 Dense 向量与 BM25 稀疏检索提升召回率。")
    doc2, parse2 = _make_doc(doc2_id, "RAG评测对比.md", "RRF 融合后使用 BGE 重排器在公开评测集上准确率明显高于纯 BM25。")
    session.docs[doc1_id], session.parses[doc1_id] = doc1, parse1
    session.docs[doc2_id], session.parses[doc2_id] = doc2, parse2

    admin_id = uuid.uuid4()
    llm = _StubLLM(
        [
            WikiIngestPlan(
                pages=[
                    CompiledWikiPageDraft(
                        slug="Hybrid RAG Guide",
                        title="混合检索架构",
                        category="技术架构",
                        summary="结合 Dense 与 BM25 提升知识库召回率。",
                        content_md="# 混合检索\n\n使用 [[reranker-guide|重排器]] 进行精排 [来源: RAG架构指南.md]。",
                        links=["reranker-guide"],
                        source_doc_ids=[str(doc1_id), fake_hallucinated_id],
                        contradictions=[],
                    )
                ],
                log_summary="新增混合检索架构词条",
            ),
            WikiIngestPlan(
                pages=[
                    CompiledWikiPageDraft(
                        slug="hybrid-rag-guide",
                        title="混合检索架构",
                        category="技术架构",
                        summary="结合 Dense、BM25 与 BGE 重排。",
                        content_md="# 混合检索\n\nRRF 后接入 BGE 重排提升准确率 [来源: RAG评测对比.md]。",
                        links=["reranker-guide"],
                        source_doc_ids=[str(doc2_id)],
                        contradictions=["2026版基准要求开启BGE重排"],
                        paragraph_sources=[{"paragraph_index": 2, "document_id": str(doc2_id), "quote": parse2.text}],
                    )
                ],
                log_summary="融合 BGE 重排评测结论",
            ),
        ]
    )

    first = await public_wiki_service.compile_document(session, doc1_id, actor_id=admin_id, llm=llm)
    assert first == {"document_id": str(doc1_id), "skipped": False, "affected_slugs": ["hybrid-rag-guide"]}
    page = session.pages["hybrid-rag-guide"]
    # Hallucinated non-public UUID must never survive validation.
    assert page.source_doc_ids == [str(doc1_id)]
    assert page.links == [] and "重排器" in page.content_md and "reranker-guide" not in page.content_md
    assert page.version == 1
    assert session.ingestions[doc1_id].status == "compiled"

    # Re-compiling identical doc without force skips LLM calls.
    skipped = await public_wiki_service.compile_document(session, doc1_id, actor_id=admin_id, llm=llm)
    assert skipped["skipped"] is True
    assert len(llm.calls) == 1

    # Second document updates the same slug and preserves Doc1 provenance alongside Doc2.
    second = await public_wiki_service.compile_document(session, doc2_id, actor_id=admin_id, llm=llm)
    assert second["affected_slugs"] == ["hybrid-rag-guide"]
    assert page.source_doc_ids == [str(doc1_id), str(doc2_id)]
    assert page.version == 2
    assert page.contradictions == ["2026版基准要求开启BGE重排"]
    assert len(session.logs) == 2

    # Chat retrieval context matches compiled page and attaches wiki_slug metadata.
    wiki_hits = await public_wiki_service.search_wiki_context(session, "如何做混合检索与BGE重排")
    assert len(wiki_hits) == 1
    assert wiki_hits[0]["wiki_slug"] == "hybrid-rag-guide"
    assert wiki_hits[0]["chunk_metadata"]["wiki_slug"] == "hybrid-rag-guide"
    assert wiki_hits[0]["document_id"] == str(doc2_id)
    assert wiki_hits[0]["content"] == parse2.text

    evidence = ChatEvidence()
    registered = evidence.references(wiki_hits)
    assert registered[0]["citation_id"] == "1"
    assert evidence.sources[0]["wiki_slug"] == "hybrid-rag-guide"
    assert evidence.sources[0]["title"] == "RAG评测对比.md"
    assert evidence.sources[0]["wiki_title"] == "混合检索架构"
    direct_then_wiki = ChatEvidence()
    direct_then_wiki.references([{**wiki_hits[0], "chunk_metadata": {"title": "RAG评测对比.md"}}])
    direct_then_wiki.references(wiki_hits)
    assert len(direct_then_wiki.sources) == 1
    assert direct_then_wiki.sources[0]["wiki_title"] == "混合检索架构"


@pytest.mark.asyncio
async def test_unpublish_and_lint_separates_unreferenced_pages_from_source_orphans():
    session = FakeWikiSession()
    doc1_id = uuid.uuid4()
    doc2_id = uuid.uuid4()
    doc1, parse1 = _make_doc(doc1_id, "公开A.md", "关于 Agent 工作流编排的规范说明。")
    doc2, parse2 = _make_doc(doc2_id, "公开B.md", "尚未编译的新资料内容。")
    session.docs[doc1_id], session.parses[doc1_id] = doc1, parse1
    session.docs[doc2_id], session.parses[doc2_id] = doc2, parse2

    session.add(
        PublicWikiPage(
            slug="overview",
            title="知识库总览",
            category="系统综述",
            summary="总览页面",
            content_md="总览页引用 [[missing-page]]",
            links=["missing-page"],
            source_doc_ids=[str(doc1_id)],
            contradictions=[],
            version=1,
        )
    )
    session.add(
        PublicWikiPage(
            slug="orphan-topic",
            title="孤立词条",
            category="专项主题",
            summary="没有被其他词条链接的页面",
            content_md="正文内容",
            links=[],
            source_doc_ids=[str(doc1_id), str(uuid.uuid4())],
            contradictions=[],
            version=1,
        )
    )
    session.add(PublicWikiPage(
        slug="unreferenced-topic", title="未被引用但可浏览", summary="有效来源仍然公开",
        category="专项主题", content_md="正文内容", links=[], source_doc_ids=[str(doc1_id)], version=1,
    ))

    session.add(PublicWikiPage(
        slug="linked-topic", title="公开词条", summary="仍然公开", category="系统综述",
        content_md="公开词条 [[overview]]", source_doc_ids=[str(doc2_id)], links=["overview"],
        contradictions=[], version=1,
    ))
    session.pages["overview"].links.append("linked-topic")
    llm = _StubLLM(
        [
            WikiLintPlan(
                contradictions=[WikiLintSemanticFinding(slug="linked-topic", issue="与总览中默认端口配置存在差异")],
                summary="发现 1 处语义冲突",
            )
        ]
    )
    report = await public_wiki_service.lint_wiki(session, use_llm=True, llm=llm)
    assert report["stale_sources_cleaned"] == 1
    assert report["broken_links"] == {"overview": ["missing-page"]}
    assert report["orphan_pages"] == []
    assert report["unreferenced_pages"] == ["unreferenced-topic"]
    assert set(report["uncompiled_doc_ids"]) == {str(doc1_id), str(doc2_id)}
    assert report["llm_checked"] is True
    assert report["semantic_suggestions"] == {"linked-topic": ["与总览中默认端口配置存在差异"]}
    assert session.pages["linked-topic"].contradictions == []
    assert session.pages["orphan-topic"].needs_rebuild is True

    # Unpublishing doc1 strips doc1 from all Wiki pages and appends an unlink log.
    affected = await public_wiki_service.handle_unpublished_document(
        session, doc1_id, filename="公开A.md", action="unlink"
    )
    assert set(affected) == {"overview", "orphan-topic", "unreferenced-topic"}
    assert session.pages["overview"].source_doc_ids == []
    assert session.logs[-1].action == "unlink"


@pytest.mark.asyncio
async def test_wiki_api_rbac_and_page_lookup():
    session = FakeWikiSession()
    doc_id, context_id = uuid.uuid4(), uuid.uuid4()
    doc, parse = _make_doc(doc_id, "STAR法则指南.md", "STAR 法则包括情境、任务、行动、结果四个部分。")
    session.docs[doc_id], session.parses[doc_id] = doc, parse
    session.docs[context_id], session.parses[context_id] = _make_doc(context_id, "量化技巧.md", "用数字表达项目成果。")
    session.add(PublicWikiIngestion(document_id=context_id, status="compiled", affected_slugs=["quantified-impact"]))
    session.add(
        PublicWikiPage(
            slug="star-method",
            title="STAR 法则",
            category="简历优化",
            summary="结构化描述项目经历的核心框架",
            content_md=f"{parse.text} 建议配合 [[quantified-impact|量化结果]] 使用。",
            links=["quantified-impact"],
            source_doc_ids=[str(doc_id), str(context_id)],
            paragraph_sources=[{"paragraph_index": 1, "document_id": str(doc_id), "quote": parse.text}],
            contradictions=[],
            version=1,
        )
    )
    session.add(
        PublicWikiPage(
            slug="quantified-impact",
            title="量化成果表达",
            category="简历优化",
            summary="用指标和前后对比体现贡献",
            content_md="参见 [[star-method|STAR 法则]]。",
            links=["star-method"],
            source_doc_ids=[str(doc_id)],
            contradictions=[],
            version=1,
        )
    )

    normal_user = SimpleNamespace(id=uuid.uuid4(), username="alice", is_admin=False, is_active=True)
    admin_user = SimpleNamespace(id=uuid.uuid4(), username="admin", is_admin=True, is_active=True)
    active_user = [normal_user]

    async def override_db():
        yield session

    async def override_user():
        return active_user[0]

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[operation_user] = override_user
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            idx_resp = await client.get("/api/knowledge/wiki/index")
            assert idx_resp.status_code == 200
            idx_data = idx_resp.json()
            assert idx_data["stats"]["total_pages"] == 2
            assert len(idx_data["graph"]["edges"]) == 2

            page_resp = await client.get("/api/knowledge/wiki/pages/star-method")
            assert page_resp.status_code == 200
            page_data = page_resp.json()
            assert [source["filename"] for source in page_data["sources"]] == ["STAR法则指南.md"]
            assert page_data["source_doc_ids"] == [str(doc_id)] and page_data["source_count"] == 1
            assert session.pages["star-method"].source_doc_ids == [str(doc_id), str(context_id)]
            assert page_data["related_pages"][0]["slug"] == "quantified-impact"
            assert page_data["backlinks"][0]["slug"] == "quantified-impact"
            no_evidence = await client.get("/api/knowledge/wiki/pages/quantified-impact")
            assert no_evidence.json()["sources"] == []

            missing_resp = await client.get("/api/knowledge/wiki/pages/no-such-slug")
            assert missing_resp.status_code == 404

            # Non-admin must be blocked from mutating/compiling/linting Wiki.
            assert (await client.post("/api/knowledge/wiki/compile", json={"limit": 2})).status_code == 403
            assert (await client.post("/api/knowledge/wiki/compile-all", json={})).status_code == 403
            assert (await client.post("/api/knowledge/wiki/lint", json={"use_llm": False})).status_code == 403
            assert (
                await client.put(
                    "/api/knowledge/wiki/pages/star-method",
                    json={"title": "x", "category": "y", "summary": "z", "content_md": "m"},
                )
            ).status_code == 403
            logs_user = await client.get("/api/knowledge/wiki/logs")
            assert logs_user.status_code == 200
            assert logs_user.json()["ingestions"] == []

            # Admin can compile, lint, edit, and view ingestion queue.
            active_user[0] = admin_user
            orig_structured = bailian_service.structured_chat

            async def fake_structured_chat(**kwargs):
                return WikiIngestPlan(
                    pages=[
                        CompiledWikiPageDraft(
                            slug="star-method",
                            title="STAR 法则",
                            category="简历优化",
                            summary="结构化表达项目经历的核心框架",
                            content_md="STAR 包含四要素 [[quantified-impact|量化结果]]。",
                            links=["quantified-impact"],
                            source_doc_ids=[str(doc_id)],
                            contradictions=[],
                        )
                    ],
                    log_summary="增量编译 STAR 法则指南",
                )

            bailian_service.structured_chat = fake_structured_chat
            try:
                compile_resp = await client.post("/api/knowledge/wiki/compile", json={"limit": 2})
                assert compile_resp.status_code == 200
                assert compile_resp.json()["compiled_doc_ids"] == [str(doc_id)]
            finally:
                bailian_service.structured_chat = orig_structured

            lint_resp = await client.post("/api/knowledge/wiki/lint", json={"use_llm": False})
            assert lint_resp.status_code == 200
            edit_resp = await client.put(
                "/api/knowledge/wiki/pages/star-method",
                json={
                    "title": "STAR 法则（修订）",
                    "category": "简历优化",
                    "summary": "结构化表达项目经历",
                    "content_md": "修订后的内容 [[quantified-impact|量化]]。",
                    "contradictions": [],
                },
            )
            assert edit_resp.status_code == 200
            assert edit_resp.json()["version"] == 3
            logs_admin = await client.get("/api/knowledge/wiki/logs")
            assert logs_admin.status_code == 200
            assert len(logs_admin.json()["ingestions"]) == 2
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_full_compile_resumes_from_durable_cursor_and_fences_expired_owner(db, monkeypatch):
    from datetime import timedelta

    from app.core.models import User
    from app.services.public_wiki import PublicWikiService

    monkeypatch.setattr(settings, "WIKI_COMPILE_CONCURRENCY", 1)
    admin_id = uuid.uuid4()
    docs = []
    async with db() as session:
        session.add(User(id=admin_id, username=admin_id.hex[:16], password_hash=uuid.uuid4().hex, is_admin=True))
        await session.flush()
        for n in range(2):
            doc, parse = _make_doc(uuid.uuid4(), f"资料{n}.md", f"这是第 {n} 篇用于编译测试的公开资料。")
            doc.owner_id = admin_id
            session.add(doc)
            await session.flush()
            session.add(parse)
            docs.append(doc.id)
        await session.commit()
        started = await public_wiki_service.start_full_compile(session, actor_id=admin_id)
        assert started["started"] and started["job"]["total"] == 2
        await session.commit()

    async with db() as worker:
        first = await wiki_compile_queue.claim(worker)
        await worker.commit()
    async with db() as competing:
        assert await wiki_compile_queue.claim(competing) is None
        await competing.commit()

    async with db() as session:
        control = await session.get(PublicWikiCompileControl, 1)
        index = str(first[4])
        leases = dict(control.batch["leases"])
        leases[index] = {**leases[index], "until": (datetime.now(UTC) - timedelta(seconds=1)).isoformat()}
        control.batch = {**control.batch, "leases": leases}
        await session.commit()

    async def run_one(worker, work, slug):
        draft = CompiledWikiPageDraft(slug=slug, title=f"词条 {slug}", summary="摘要",
                                      content_md="整理后的正文。", source_doc_ids=[str(work[0])])
        llm = _StubLLM([WikiIngestPlan(pages=[draft], log_summary="编译资料")])
        monkeypatch.setattr("app.services.public_wiki.bailian_service.structured_chat", llm.structured_chat)
        return await wiki_compile_queue.run_claimed(worker, PublicWikiService(), work)

    async with db() as replacement:
        recovered = await wiki_compile_queue.claim(replacement)
        assert recovered[0] == first[0] and recovered[3] != first[3]
        await replacement.commit()
    async with db() as stale:
        assert await run_one(stale, first, "stale") is None
        assert await stale.get(PublicWikiPage, "stale") is None

    async with db() as worker:
        assert await run_one(worker, recovered, "fresh")
    async with db() as next_worker:
        job = await wiki_compile_queue.status(next_worker)
        assert (job["processed"], job["compiled"], job["running"]) == (1, 1, True)
        remaining = await wiki_compile_queue.claim(next_worker)
        assert remaining[0] == next(doc_id for doc_id in docs if doc_id != first[0])
        await next_worker.commit()

    async with db() as admin:
        assert (await wiki_compile_queue.stop(admin))["stop_requested"]
        await admin.commit()
    async with db() as worker:
        assert await run_one(worker, remaining, "next")
        final = await wiki_compile_queue.status(worker)
        assert (final["processed"], final["compiled"], final["failed"], final["running"]) == (2, 2, 0, False)


@pytest.mark.asyncio
@pytest.mark.parametrize('distinct_slug', [False, True])
async def test_full_compile_four_workers_merge_collisions_and_drain_on_stop(db, monkeypatch, distinct_slug):
    import asyncio

    from app.core.models import User

    monkeypatch.setattr(settings, "WIKI_COMPILE_CONCURRENCY", 4)
    owner = uuid.uuid4()
    async with db() as session:
        session.add(User(id=owner, username=owner.hex[:16], password_hash=uuid.uuid4().hex, is_admin=True))
        await session.flush()
        for n in range(5):
            doc, parse = _make_doc(uuid.uuid4(), f"PostgreSQL {n}.md", "PostgreSQL 公开资料的完整正文。")
            doc.owner_id = owner
            session.add(doc)
            await session.flush()
            session.add(parse)
        await session.commit()
        assert (await public_wiki_service.start_full_compile(session, actor_id=owner))["job"]["total"] == 5
        await session.commit()

    async def claim():
        async with db() as session:
            work = await wiki_compile_queue.claim(session)
            await session.commit()
            return work

    claims = sorted(filter(None, await asyncio.gather(*(claim() for _ in range(5)))), key=lambda w: w[4])
    assert [work[4] for work in claims] == [0, 1, 2, 3]
    assert len({work[0] for work in claims}) == 4

    by_document = {str(work[0]): index for index, work in enumerate(claims)}
    ready = [asyncio.Event() for _ in claims]
    release = [asyncio.Event() for _ in claims]
    calls = [0] * len(claims)

    async def generate(**kwargs):
        context = kwargs["user_prompt"]
        document_id = context.split("【已核验公开的原始文档】\n文档 ID ", 1)[1].split(" ", 1)[0]
        index = by_document[document_id]
        calls[index] += 1
        ready[index].set()
        await release[index].wait()
        content = f"第 {index} 份资料。"
        if index == 0 and calls[index] > 1:
            assert "第 1 份资料。" in context
            content += "第 1 份资料。"
        slug = "postgresql" if index < 2 else f"other-{index}"
        if distinct_slug and index == 0 and calls[index] == 1:
            slug = 'duplicate-postgres'
        return WikiIngestPlan(pages=[CompiledWikiPageDraft(
            slug=slug, title="PostgreSQL" if index < 2 else f"其他主题 {index}",
            summary="数据库资料", content_md=content,
        )], log_summary="编译资料")

    async def run(work):
        async with db() as worker:
            return await wiki_compile_queue.run_claimed(worker, public_wiki_service, work)

    monkeypatch.setattr(bailian_service, "structured_chat", generate)
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        running = [tasks.create_task(run(work)) for work in claims]
        await asyncio.gather(*(event.wait() for event in ready))
        async with db() as admin:
            assert (await wiki_compile_queue.status(admin))["active"] == 4
            job = await wiki_compile_queue.stop(admin)
            assert job["running"] and job["stop_requested"]
            await admin.commit()
        assert await claim() is None

        # Complete slot 1 first. Slot 0 must recompile against that published version.
        release[1].set()
        assert await running[1]
        async with db() as session:
            job = await wiki_compile_queue.status(session)
            assert (job["processed"], job["active"], job["running"]) == (1, 3, True)

        release[0].set()
        assert await running[0]
        for event in release[2:]:
            event.set()
        assert all(await asyncio.gather(*running[2:]))
    assert calls[:2] == [2, 1]

    async with db() as session:
        page = await session.get(PublicWikiPage, "postgresql")
        assert await session.get(PublicWikiPage, 'duplicate-postgres') is None
        assert page.version == 2 and page.content_md == "第 0 份资料。第 1 份资料。"
        assert set(page.source_doc_ids) == {str(work[0]) for work in claims[:2]}
        final = await wiki_compile_queue.status(session)
        assert (final["processed"], final["compiled"], final["active"], final["running"]) == (4, 4, 0, False)
    assert await claim() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("lease_expired", [False, True])
async def test_full_compile_starts_with_existing_single_document_lease(db, monkeypatch, lease_expired):
    from datetime import timedelta

    from app.core.models import User

    owner, doc_id = uuid.uuid4(), uuid.uuid4()
    async with db() as session:
        session.add(User(id=owner, username=owner.hex[:16], password_hash=uuid.uuid4().hex, is_admin=True))
        await session.flush()
        doc, parse = _make_doc(doc_id, "正在编译.md", "测试正在编译的公开原文。")
        doc.owner_id = owner
        session.add(doc)
        await session.flush()
        session.add(parse)
        await session.commit()
        await public_wiki_service.sync_ingestion_queue(session)
        await session.commit()
        manual = await wiki_compile_queue.claim(session, doc_id, actor_id=owner)
        await session.commit()
        if lease_expired:
            control = await session.get(PublicWikiCompileControl, 1)
            control.lease_until = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()

    async with db() as session:
        started = await public_wiki_service.start_full_compile(session, actor_id=owner)
        assert started["started"]
        assert started["job"]["total"] == 1
        assert started["job"]["waiting_for_current"] is not lease_expired
        await session.commit()

    llm = _StubLLM([WikiIngestPlan(pages=[CompiledWikiPageDraft(
        slug="shared-job", title="待编译资料", summary="摘要", content_md="编译后正文。",
    )], log_summary="编译")])
    monkeypatch.setattr(bailian_service, "structured_chat", llm.structured_chat)
    if not lease_expired:
        async with db() as session:
            assert await wiki_compile_queue.claim(session) is None
            await session.commit()
        async with db() as session:
            result = await wiki_compile_queue.run_claimed(session, public_wiki_service, manual)
            assert not result["skipped"]

    async with db() as session:
        claimed = await wiki_compile_queue.claim(session)
        assert claimed[0] == doc_id and claimed[3] != manual[3]
        await session.commit()
        assert not (await wiki_compile_queue.status(session))["waiting_for_current"]
        result = await wiki_compile_queue.run_claimed(session, public_wiki_service, claimed)
        assert result["skipped"] is not lease_expired
        job = await wiki_compile_queue.status(session)
        assert not job["running"] and job["processed"] == 1
        assert len(llm.calls) == 1


@pytest.mark.asyncio
async def test_admin_wiki_compile_and_lint_do_not_consume_credits():
    from app.services.credits import ModelCharge, billing_scope, credit_actor

    session = FakeWikiSession()
    doc_id = uuid.uuid4()
    doc, parse = _make_doc(doc_id, "免费运维.md", "管理员编译公共 Wiki 不应扣除管理员应用积分。")
    session.docs[doc_id], session.parses[doc_id] = doc, parse

    admin_user = SimpleNamespace(id=uuid.uuid4(), username="admin", is_admin=True, is_active=True)

    async def override_db():
        yield session

    async def override_admin():
        # Simulate production operation_user setting outer billing_scope on admin requests.
        with billing_scope(admin_user.id, "/api/knowledge/wiki/compile"):
            yield admin_user

    seen_actors = []
    orig_structured = bailian_service.structured_chat

    async def inspect_structured(**kwargs):
        seen_actors.append(credit_actor.get())
        charge = await ModelCharge.begin("qwen3.8-max-0902", [{"content": "test"}], 64)
        assert charge.entry_id is None and charge.owner_id is None
        return WikiIngestPlan(
            pages=[
                CompiledWikiPageDraft(
                    slug="admin-free-compile",
                    title="免费运维说明",
                    category="系统综述",
                    summary="管理员增量编译免扣积分。",
                    content_md="免扣积分校验 [来源: 免费运维.md]。",
                    links=[],
                    source_doc_ids=[str(doc_id)],
                )
            ],
            log_summary="测试免扣积分",
        )

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = override_admin
    app.dependency_overrides[operation_user] = override_admin
    bailian_service.structured_chat = inspect_structured
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post("/api/knowledge/wiki/compile", json={"limit": 1})
            assert resp.status_code == 200
            assert seen_actors == [None]
            lint_resp = await client.post("/api/knowledge/wiki/lint", json={"use_llm": False})
            assert lint_resp.status_code == 200
    finally:
        bailian_service.structured_chat = orig_structured
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_wiki_compile_model_restores_billing_context_after_failure():
    import time

    from app.core.limits import InvocationBudget, charge_model_call, invocation_budget
    from app.services.credits import ModelCharge, billing_scope, credit_actor

    session = FakeWikiSession()
    doc_id, admin_id = uuid.uuid4(), uuid.uuid4()
    session.docs[doc_id], session.parses[doc_id] = _make_doc(doc_id, "公开资料.md", "可编译的公开资料正文。")

    class FailingCompiler:
        async def structured_chat(self, **kwargs):
            assert credit_actor.get() is None
            charge_model_call()
            charge = await ModelCharge.begin("test-model", [{"content": "test"}], 64)
            assert charge.entry_id is None
            raise RuntimeError("编译模型不可用")

    budget = InvocationBudget(time.monotonic() + 10, 1)
    token = invocation_budget.set(budget)
    try:
        with billing_scope(admin_id, "/api/knowledge/wiki/compile"):
            original_actor = credit_actor.get()
            with pytest.raises(RuntimeError, match="编译模型不可用"):
                await public_wiki_service.compile_document(session, doc_id, actor_id=admin_id, llm=FailingCompiler())
            assert credit_actor.get() is original_actor
            assert original_actor.summary.receipts == {}
        assert budget.calls == 1
        assert session.ingestions[doc_id].status == "failed"
    finally:
        invocation_budget.reset(token)


@pytest.mark.asyncio
async def test_revocation_during_compile_hides_page_and_only_public_source_can_rebuild(db, monkeypatch):
    from sqlalchemy import select

    from app.core.models import User

    monkeypatch.setattr(settings, "WIKI_AUTO_COMPILE_ENABLED", True)
    owner, revoked_id, retained_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    revoked_quote = "PostgreSQL 已撤回资料中的版本分支说明。"
    retained_quote = "PostgreSQL 公共指南说明如何使用文章中的锁和重试。"
    async with db() as session:
        session.add(User(id=owner, username=owner.hex[:16], password_hash=uuid.uuid4().hex, is_admin=True))
        await session.flush()
        for doc_id, name, quote in ((revoked_id, "撤回资料.md", revoked_quote), (retained_id, "保留资料.md", retained_quote)):
            doc, parse = _make_doc(doc_id, name, quote)
            doc.owner_id = owner
            session.add(doc)
            await session.flush()
            session.add(parse)
        session.add(PublicWikiPage(
            slug="pg-guide", title="PostgreSQL 指南", category="数据库", summary="PostgreSQL 操作说明",
            content_md=revoked_quote, source_doc_ids=[str(revoked_id), str(retained_id)], version=1,
            paragraph_sources=[{"paragraph_index": 1, "document_id": str(revoked_id), "quote": revoked_quote}],
        ))
        await session.commit()
        await public_wiki_service.sync_ingestion_queue(session)
        await session.commit()
        work = await wiki_compile_queue.claim(session, revoked_id, actor_id=owner)
        await session.commit()

    async def revoke_while_generating(**_):
        async with db() as other:
            doc = await other.get(Document, revoked_id, with_for_update=True)
            doc.visibility = "private"
            await public_wiki_service.handle_unpublished_document(other, revoked_id, filename=doc.filename)
            await other.commit()
        return WikiIngestPlan(pages=[CompiledWikiPageDraft(
            slug="pg-guide", title="PostgreSQL 旧版本", summary="说明", content_md=revoked_quote,
        )], log_summary="旧版本")

    monkeypatch.setattr(bailian_service, "structured_chat", revoke_while_generating)
    async with db() as worker:
        assert await wiki_compile_queue.run_claimed(worker, public_wiki_service, work) is None
    async with db() as session:
        assert await public_wiki_service.get_page(session, "pg-guide") is None
        assert (await public_wiki_service.get_index(session))["pages"] == []
        assert await public_wiki_service.search_wiki_context(session, "PostgreSQL") == []
        assert (await session.get(PublicWikiIngestion, revoked_id)).status == "unlinked"
        scheduled = await wiki_compile_queue.claim(session)
        assert scheduled[0] == retained_id
        await session.commit()

    async def rebuild(**kwargs):
        assert retained_quote in kwargs["user_prompt"] and revoked_quote not in kwargs["user_prompt"]
        return WikiIngestPlan(pages=[CompiledWikiPageDraft(
            slug="pg-guide", title="PostgreSQL 公开指南", summary="PostgreSQL 锁和重试", content_md=retained_quote,
            paragraph_sources=[{"paragraph_index": 1, "document_id": str(retained_id), "quote": retained_quote}],
        )], log_summary="公开证据重建")

    monkeypatch.setattr(bailian_service, "structured_chat", rebuild)
    async with db() as worker:
        assert await wiki_compile_queue.run_claimed(worker, public_wiki_service, scheduled)
    async with db() as session:
        row = (await session.execute(select(PublicWikiPage).where(PublicWikiPage.slug == "pg-guide"))).scalar_one()
        assert row.source_doc_ids == [str(retained_id)]
        assert (await public_wiki_service.get_page(session, "pg-guide"))["content_md"] == retained_quote
        hits = await public_wiki_service.search_wiki_context(session, "PostgreSQL")
        assert [(hit["document_id"], hit["content"]) for hit in hits] == [(str(retained_id), retained_quote)]


@pytest.mark.asyncio
async def test_model_budget_failure_releases_wiki_lease_and_marks_retryable(db, monkeypatch):
    from app.core.limits import BudgetExceeded
    from app.core.models import User

    owner, doc_id = uuid.uuid4(), uuid.uuid4()
    async with db() as session:
        session.add(User(id=owner, username=owner.hex[:16], password_hash=uuid.uuid4().hex, is_admin=True))
        await session.flush()
        doc, parse = _make_doc(doc_id, "限制测试.md", "公开的段落内容。")
        doc.owner_id = owner
        session.add(doc)
        await session.flush()
        session.add(parse)
        await session.flush()
        await public_wiki_service.queue_public_document(session, doc)
        await session.commit()
        work = await wiki_compile_queue.claim(session, doc_id, actor_id=owner)
        await session.commit()

    async def exhausted(**_):
        raise BudgetExceeded("调用次数达到上限")

    monkeypatch.setattr(bailian_service, "structured_chat", exhausted)
    async with db() as worker:
        with pytest.raises(BudgetExceeded):
            await wiki_compile_queue.run_claimed(worker, public_wiki_service, work)
    async with db() as session:
        assert (await session.get(PublicWikiIngestion, doc_id)).status == "failed"
        assert (await session.get(PublicWikiCompileControl, 1)).lease_token is None
        assert (await wiki_compile_queue.claim(session, doc_id, actor_id=owner))[0] == doc_id


@pytest.mark.asyncio
async def test_failed_only_compile_preserves_other_documents_and_logs_safe_diagnostics(db, monkeypatch, caplog):
    from app.core.models import User

    owner = uuid.uuid4()
    bad_schema, truncated, compiled, pending = (uuid.uuid4() for _ in range(4))
    async with db() as session:
        session.add(User(id=owner, username=owner.hex[:16], password_hash=uuid.uuid4().hex, is_admin=True))
        await session.flush()
        for doc_id, state in ((bad_schema, 'failed'), (truncated, 'failed'), (compiled, 'compiled'), (pending, 'pending')):
            doc, parse = _make_doc(doc_id, f'{doc_id}.md', '公开原文，测试编译失败的持久化日志。')
            doc.owner_id = owner
            session.add(doc)
            await session.flush()
            session.add(parse)
            await session.flush()
            row = await public_wiki_service.queue_public_document(session, doc)
            row.status = state
        await session.commit()
        job = await wiki_compile_queue.start(session, owner, include_failed=True, force=False, failed_only=True)
        assert job['started'] and job['job']['total'] == 2
        await session.commit()

    async def fake_reply(**kwargs):
        finish_reason = 'length' if str(truncated) in kwargs['messages'][1]['content'] else 'stop'
        raw = json.dumps({'log_summary': '摘要', 'pages': [{
            'slug': 'wiki-test', 'title': '标题', 'summary': '摘要', 'content_md': 'sensitive-fixture-output',
            'paragraph_sources': [{'paragraph_index': 1, 'document_id': str(bad_schema), 'quote': '太短'}],
        }]})
        return SimpleNamespace(
            choices=[SimpleNamespace(finish_reason=finish_reason, message=SimpleNamespace(content=raw))],
            usage=SimpleNamespace(completion_tokens=kwargs['max_tokens']),
        )

    monkeypatch.setattr(bailian_service, '_chat_retry', fake_reply)
    async with db() as session:
        remaining = {bad_schema, truncated}
        for _ in range(2):
            work = await wiki_compile_queue.claim(session)
            assert work[0] in remaining
            remaining.remove(work[0])
            await session.commit()
            assert await wiki_compile_queue.run_claimed(session, public_wiki_service, work) is None
        assert await wiki_compile_queue.claim(session) is None
        admin_logs = await public_wiki_service.get_logs(session, include_ingestions=True)
        details = {row['details']['document_id']: row['details'] for row in admin_logs['logs']}
        assert details[str(bad_schema)]['validation_fields'] == [
            {'path': 'pages[0].paragraph_sources[0].quote', 'type': 'string_too_short'},
        ]
        truncation = details[str(truncated)]
        assert truncation['error_code'] == 'output_truncated' and truncation['finish_reason'] == 'length'
        assert truncation['output_tokens'] == truncation['max_output_tokens']
        assert 'sensitive-fixture-output' not in repr(admin_logs)
        assert not (await public_wiki_service.get_logs(session))['logs']
        for doc_id, state in ((compiled, 'compiled'), (pending, 'pending')):
            row = await session.get(PublicWikiIngestion, doc_id)
            assert (row.status, row.attempts) == (state, 0)
    assert any(getattr(record, 'error_code', '') == 'invalid_schema' for record in caplog.records)
    assert any(getattr(record, 'finish_reason', '') == 'length' for record in caplog.records)


@pytest.mark.asyncio
async def test_compile_preserves_retained_evidence_and_avoids_candidate_source_bloat():
    session = FakeWikiSession()
    doc1_id, doc2_id, unrelated_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    tail_quote = "尾部原始数据：超过三千字符后的可核验关键指标增长百分之四十。"
    doc1_text = ("无关前缀铺垫信息。" * 500) + tail_quote
    doc2_text = "新增实证结论：第二份公开资料提供了明确的对照实验数据支持。"
    unrelated_text = "第三份候选词条关联资料仅作为目录上下文出现。"
    for doc_id, name, body in (
        (doc1_id, "长文档一.md", doc1_text),
        (doc2_id, "新增文档二.md", doc2_text),
        (unrelated_id, "候选关联文档三.md", unrelated_text),
    ):
        session.docs[doc_id], session.parses[doc_id] = _make_doc(doc_id, name, body)

    session.add(PublicWikiPage(
        slug="overview", title="知识库总览", category="系统综述", summary="总览",
        content_md="总览段落。", links=[], source_doc_ids=[str(unrelated_id)],
        paragraph_sources=[{"paragraph_index": 1, "document_id": str(unrelated_id), "quote": unrelated_text}],
        version=1,
    ))
    session.add(PublicWikiPage(
        slug="mlops-path", title="MLOps 迁移路径", category="职业发展", summary="MLOps 核心能力",
        content_md=f"# MLOps 路径\n\n{tail_quote}", links=[], source_doc_ids=[str(doc1_id)],
        paragraph_sources=[{"paragraph_index": 2, "document_id": str(doc1_id), "quote": tail_quote}],
        version=1,
    ))

    llm = _StubLLM([
        WikiIngestPlan(
            pages=[
                CompiledWikiPageDraft(
                    slug="mlops-path",
                    title="MLOps 迁移路径",
                    category="职业发展",
                    summary="融合两份资料后的 MLOps 能力要求。",
                    content_md=f"# MLOps 路径\n\n{tail_quote}\n\n{doc2_text}",
                    links=[],
                    source_doc_ids=[str(doc2_id)],
                    paragraph_sources=[],
                ),
                CompiledWikiPageDraft(
                    slug="fresh-topic",
                    title="新独立主题",
                    category="职业发展",
                    summary="仅由文档二产生的新词条。",
                    content_md=f"# 新主题\n\n{doc2_text}",
                    links=[],
                    source_doc_ids=[str(doc2_id)],
                    paragraph_sources=[],
                ),
            ],
            log_summary="补充 MLOps 与新主题",
        )
    ])

    result = await public_wiki_service.compile_document(session, doc2_id, actor_id=uuid.uuid4(), llm=llm)
    assert set(result["affected_slugs"]) == {"mlops-path", "fresh-topic"}

    updated = session.pages["mlops-path"]
    assert set(updated.source_doc_ids) == {str(doc1_id), str(doc2_id)}
    assert str(unrelated_id) not in updated.source_doc_ids
    assert [(item["paragraph_index"], item["document_id"]) for item in updated.paragraph_sources] == [
        (2, str(doc1_id)),
        (3, str(doc2_id)),
    ]

    fresh = session.pages["fresh-topic"]
    assert fresh.source_doc_ids == [str(doc2_id)]
    assert str(unrelated_id) not in fresh.source_doc_ids
    assert [(item["paragraph_index"], item["document_id"]) for item in fresh.paragraph_sources] == [
        (2, str(doc2_id)),
    ]


@pytest.mark.asyncio
async def test_repair_api_enforces_rbac_conflict_and_repairs_multi_source_catalog(db):
    from app.core.models import User

    owner = uuid.uuid4()
    doc1_id, doc2_id = uuid.uuid4(), uuid.uuid4()
    quote = "多来源词条的正文句子需要通过原文最长连续片段自动恢复段落证据。"
    async with db() as session:
        session.add(User(id=owner, username=owner.hex[:16], password_hash=uuid.uuid4().hex, is_admin=True))
        await session.flush()
        for doc_id, text in ((doc1_id, "其他无关背景文档。"), (doc2_id, f"前置说明。\n{quote}")):
            doc, parse = _make_doc(doc_id, f"{doc_id}.md", text)
            doc.owner_id = owner
            session.add(doc)
            await session.flush()
            session.add(parse)
        session.add(PublicWikiPage(
            slug="dup-a", title="Agent 架构", content_md="主体段落 [[dead-slug|失效引用]]",
            links=["dead-slug"], source_doc_ids=[str(doc1_id)],
            paragraph_sources=[{"paragraph_index": 1, "document_id": str(doc1_id), "quote": "其他无关背景文档。"}],
            version=2,
        ))
        session.add(PublicWikiPage(
            slug="dup-b", title="ａｇｅｎｔ　架构", content_md=quote,
            links=[], source_doc_ids=[str(doc2_id)],
            paragraph_sources=[{"paragraph_index": 1, "document_id": str(doc2_id), "quote": quote}],
            version=1,
        ))
        session.add(PublicWikiPage(
            slug="multi-no-ev", title="无证据多源词条", content_md=quote,
            links=[], source_doc_ids=[str(doc1_id), str(doc2_id)],
            paragraph_sources=[], version=1,
        ))
        await session.commit()

    normal_user = SimpleNamespace(id=uuid.uuid4(), username="user", is_admin=False, is_active=True)
    admin_user = SimpleNamespace(id=owner, username="admin", is_admin=True, is_active=True)
    active_user = [normal_user]

    async def override_db():
        async with db() as session:
            yield session

    async def override_user():
        return active_user[0]

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[operation_user] = override_user
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.post("/api/knowledge/wiki/repair", json={})).status_code == 403

            active_user[0] = admin_user
            async with db() as session:
                await wiki_compile_queue.start(session, owner, include_failed=False, force=False)
                control = await session.get(PublicWikiCompileControl, 1)
                control.lease_token = uuid.uuid4()
                control.lease_document_id = doc1_id
                control.lease_until = datetime.now(UTC).replace(year=2099)
                await session.commit()

            busy_resp = await client.post("/api/knowledge/wiki/repair", json={})
            assert busy_resp.status_code == 409

            async with db() as session:
                control = await session.get(PublicWikiCompileControl, 1)
                control.lease_token = control.lease_document_id = control.lease_until = None
                control.batch = {}
                await session.commit()

            bad_merge = await client.post(
                "/api/knowledge/wiki/repair",
                json={"merges": {"missing-slug": ["dup-b"]}},
            )
            assert bad_merge.status_code == 409

            resp = await client.post("/api/knowledge/wiki/repair", json={"merge_duplicates": True})
            assert resp.status_code == 200
            data = resp.json()
            assert data["merges"] == [{"primary": "dup-a", "aliases": ["dup-b"], "sources": 2, "paragraph_evidence": 2}]
            assert data["unwrapped_links"] == 1
            assert data["restored_evidence"] == ["multi-no-ev"]
    finally:
        app.dependency_overrides.clear()

    async with db() as session:
        repaired = await session.get(PublicWikiPage, "multi-no-ev")
        assert repaired.paragraph_sources == [{"paragraph_index": 1, "document_id": str(doc2_id), "quote": quote}]
        merged = await session.get(PublicWikiPage, "dup-a")
        assert "失效引用" in merged.content_md and "dead-slug" not in merged.content_md
        assert (await session.get(PublicWikiPage, "dup-b")).redirect_slug == "dup-a"


def test_wiki_semantic_candidates_cross_chunk_short_quote_and_dedupe():
    doc_split, doc_short, doc_orig, doc_novel = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    public_docs = {str(d): f"{idx}.md" for idx, d in enumerate((doc_split, doc_short, doc_orig, doc_novel))}
    allowed = set(public_docs)

    part_a = "多阶段混合检索通过倒排稀疏匹配与稠密向量召回结合"
    part_b = "并在重排环节采用交叉编码器校准片段相关性得分以避免误召回"
    split_quote = part_a + part_b
    short_quote = "拉普拉斯平滑伪计数方法论"
    orig_dup_quote = "这段证据文本已经被首轮检索命中并且内容完整存在于原始引用列表中。"
    orig_new_quote = "同一篇文档的另一段未出现在首轮引用的补充细节说明。"
    novel_quote = "全新补充文档中关于量化评测指标与延迟归因的分析结论。"

    page_split = PublicWikiPage(
        slug="split-guide", title="分段引文", category="检索", summary="", content_md="",
        source_doc_ids=[str(doc_split)], needs_rebuild=False,
        paragraph_sources=[{"paragraph_index": 1, "document_id": str(doc_split), "quote": split_quote}],
    )
    page_short = PublicWikiPage(
        slug="short-guide", title="短引文", category="检索", summary="", content_md="",
        source_doc_ids=[str(doc_short)], needs_rebuild=False,
        paragraph_sources=[{"paragraph_index": 1, "document_id": str(doc_short), "quote": short_quote}],
    )
    page_orig = PublicWikiPage(
        slug="orig-guide", title="重复文档多段落", category="检索", summary="", content_md="",
        source_doc_ids=[str(doc_orig)], needs_rebuild=False,
        paragraph_sources=[
            {"paragraph_index": 1, "document_id": str(doc_orig), "quote": orig_dup_quote},
            {"paragraph_index": 2, "document_id": str(doc_orig), "quote": orig_new_quote},
            {"paragraph_index": 3, "document_id": str(doc_orig), "quote": orig_new_quote + "追加扩展说明"},
        ],
    )
    page_novel = PublicWikiPage(
        slug="novel-guide", title="新视角", category="评测", summary="", content_md="",
        source_doc_ids=[str(doc_novel)], needs_rebuild=False,
        paragraph_sources=[{"paragraph_index": 1, "document_id": str(doc_novel), "quote": novel_quote}],
    )

    dense = [
        {"document_id": str(doc_orig), "content": orig_dup_quote + "\n" + orig_new_quote + "追加扩展说明", "score": 0.9},
        {"document_id": str(doc_split), "content": part_a + "其他后缀内容", "score": 0.85},
        {"document_id": str(doc_split), "content": "前置引导内容" + part_b, "score": 0.84},
        {"document_id": str(doc_short), "content": short_quote, "score": 0.82},
        {"document_id": str(doc_novel), "content": novel_quote, "score": 0.78},
    ]
    original = [
        {"document_id": str(doc_orig), "content": orig_dup_quote},
        {"document_id": str(uuid.uuid4()), "content": "填充条目一"},
        {"document_id": str(uuid.uuid4()), "content": "填充条目二"},
        {"document_id": str(uuid.uuid4()), "content": "填充条目三"},
    ]

    candidates = public_wiki_service._semantic_wiki_candidates(
        [page_orig, page_split, page_short, page_novel],
        dense,
        public_docs,
        allowed,
        ["检索", "评测", "平滑"],
        original,
        max_candidates=6,
    )
    slugs = [page.slug for page, _, _, _ in candidates]
    quotes_by_slug = {page.slug: quote for page, _, quote, _ in candidates}
    assert "split-guide" in slugs
    assert "short-guide" in slugs
    assert slugs.count("orig-guide") == 1
    assert quotes_by_slug["orig-guide"] != orig_dup_quote
    # Full original prefers novel documents before a distinct passage from doc_orig.
    assert slugs.index("novel-guide") < slugs.index("orig-guide")


@pytest.mark.parametrize(("original_count", "focused_count"), [(2, 2), (4, 1)])
def test_wiki_reserves_bounded_slots_for_new_sections_of_leading_document(original_count, focused_count):
    lead = str(uuid.uuid4())
    covered = "首轮已经命中的原文段落，不能占用本轮的补查位置。"
    first = "同一文档里的第一个补充段落说明计数方法。"
    related = "也是第一个命中分块中的另一条证据，应该合并配额。"
    second = "同一文档的第二个分块给出了避免零概率的操作。"
    new_docs = [str(uuid.uuid4()) for _ in range(6)]
    public_docs = {identifier: f"{identifier}.md" for identifier in [lead, *new_docs]}
    global_text = "独立文件中的相关段落给出了另一种分类方法。"

    def make_page(identifier, excerpts):
        return PublicWikiPage(slug=identifier, title=identifier, category="检索", summary="", content_md="",
            source_doc_ids=[identifier], needs_rebuild=False,
            paragraph_sources=[{"paragraph_index": i, "document_id": identifier, "quote": text}
                               for i, text in enumerate(excerpts, 1)])

    pages = [make_page(lead, [covered, first, related, second]),
             *(make_page(identifier, [global_text]) for identifier in new_docs)]
    dense = [{"document_id": identifier, "content": global_text, "score": .8} for identifier in new_docs]
    focused = [{"document_id": lead, "content": text, "score": .7}
               for text in [covered, first + related, second]]
    original = [{"document_id": lead, "content": covered}]
    original.extend({"document_id": str(uuid.uuid4()), "content": "其他检索片段"} for _ in range(original_count - 1))

    candidates = public_wiki_service._semantic_wiki_candidates(
        pages, dense, public_docs, set(public_docs), ["计数"], original, same_document=focused,
    )

    assert len(candidates) == 6
    assert [quote for _, identifier, quote, _ in candidates if identifier == lead] == [first, second][:focused_count]
    assert len({identifier for _, identifier, _, _ in candidates if identifier != lead}) == 6 - focused_count


@pytest.mark.asyncio
async def test_wiki_vector_timeout_scopes_only_milvus_not_cold_embed(monkeypatch):
    import app.services.public_wiki as pw_module

    session = FakeWikiSession()
    doc_id = uuid.uuid4()
    quote = "向量检索超时边界应当只限制在 Milvus 搜索阶段而非冷启动嵌入。"
    doc, parse = _make_doc(doc_id, "timeout.md", f"导言\n{quote}")
    session.docs[doc_id], session.parses[doc_id] = doc, parse
    session.add(PublicWikiPage(
        slug="timeout-scope", title="超时作用域", category="工程", summary="", content_md="",
        source_doc_ids=[str(doc_id)], needs_rebuild=False,
        paragraph_sources=[{"paragraph_index": 1, "document_id": str(doc_id), "quote": quote}],
    ))

    async def slow_cold_embed(_query):
        await asyncio.sleep(0.05)
        return [1.0]

    async def fast_milvus(**_kwargs):
        await asyncio.sleep(0.005)
        return [{"document_id": str(doc_id), "content": quote, "score": 0.77}]

    monkeypatch.setattr(pw_module, "_WIKI_VECTOR_TIMEOUT", 0.03)
    monkeypatch.setattr(bailian_service, "embed_query", slow_cold_embed)
    monkeypatch.setattr(milvus_service, "search", fast_milvus)
    monkeypatch.setattr(settings, "RERANKER_ENABLED", False)

    hits = await public_wiki_service.search_wiki_context(session, "向量检索超时边界怎么设置")
    assert [hit["wiki_slug"] for hit in hits] == ["timeout-scope"]


def test_limit_wiki_references_prevents_uncalibrated_or_weak_eviction():
    calibrated = [
        {"content": f"orig-{i}", "rerank_score": score}
        for i, score in enumerate((0.92, 0.86, 0.78, 0.70))
    ]
    keyword_fallback = [{"content": "fallback", "score": 5, "source": "public_wiki"}]
    weak_reranked = [{"content": "weak", "rerank_score": 0.25, "score": 0.25, "source": "public_wiki"}]
    strong_reranked = [{"content": "strong", "rerank_score": 0.55, "score": 0.55, "source": "public_wiki"}]

    assert limit_wiki_references(calibrated, keyword_fallback, limit=4) == (calibrated, [])
    assert limit_wiki_references(calibrated, weak_reranked, limit=4) == (calibrated, [])
    assert limit_wiki_references(calibrated, strong_reranked, limit=4) == (calibrated[:3], strong_reranked)
    assert limit_wiki_references(calibrated[:2], keyword_fallback, limit=4) == (calibrated[:2], keyword_fallback)


@pytest.mark.asyncio
async def test_attach_wiki_metadata_and_get_index_query_and_logs_priority(db, monkeypatch):
    from datetime import timedelta

    from app.core.models import User

    owner, doc_compiled, doc_failed = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    quote = "结构化百科词条通过正文引文对齐实现零重排开销的来源关联。"
    older = datetime.now(UTC) - timedelta(hours=2)
    newer = datetime.now(UTC)

    async with db() as session:
        session.add(User(id=owner, username=owner.hex[:16], password_hash=uuid.uuid4().hex, is_admin=True))
        await session.flush()
        d1, p1 = _make_doc(doc_compiled, "compiled.md", quote)
        d2, p2 = _make_doc(doc_failed, "failed.md", "其他公开资料段落内容。")
        d1.owner_id = d2.owner_id = owner
        session.add_all([d1, d2])
        await session.flush()
        session.add_all([p1, p2])
        session.add_all([
            PublicWikiIngestion(document_id=doc_compiled, source_hash="a" * 64, status="compiled", updated_at=newer),
            PublicWikiIngestion(document_id=doc_failed, source_hash="b" * 64, status="failed", updated_at=older),
        ])
        session.add(PublicWikiPage(
            slug="sql-index-check", title="索引检索优化", category="工程", summary="SQL 过滤测试",
            content_md="仅存在于正文中的专属体能锚点词内容。",
            source_doc_ids=[str(doc_compiled)], needs_rebuild=False, version=1,
            paragraph_sources=[{"paragraph_index": 1, "document_id": str(doc_compiled), "quote": quote}],
        ))
        await session.commit()

    def unexpected_rerank(*_args, **_kwargs):
        raise AssertionError("attach_wiki_metadata must not call reranker")

    from app.services.reranker_service import reranker_service
    monkeypatch.setattr(reranker_service, "rerank", unexpected_rerank)

    async with db() as session:
        rows = [
            {"document_id": str(doc_compiled), "content": f"前缀\n{quote}", "chunk_metadata": {"title": "compiled.md"}},
            {"document_id": str(doc_failed), "content": "完全不匹配任何引文的文本片段。", "chunk_metadata": {}},
        ]
        enriched = await public_wiki_service.attach_wiki_metadata(session, rows)
        assert enriched[0]["chunk_metadata"]["wiki_slug"] == "sql-index-check"
        assert enriched[0]["chunk_metadata"]["wiki_title"] == "索引检索优化"
        assert enriched[0]["chunk_metadata"]["source_filename"] == "compiled.md"
        assert "wiki_slug" not in enriched[1]["chunk_metadata"]

        body_hit = await public_wiki_service.get_index(session, query="专属体能锚点词")
        assert [p["slug"] for p in body_hit["pages"]] == ["sql-index-check"]
        wildcard_miss = await public_wiki_service.get_index(session, query="%")
        assert wildcard_miss["pages"] == []

        logs_payload = await public_wiki_service.get_logs(session, include_ingestions=True)
        statuses = [item["status"] for item in logs_payload["ingestions"]]
        assert statuses == ["failed", "compiled"]


@pytest.mark.asyncio
async def test_wiki_api_pagination_subgraph_evidence_and_log_filters(db):
    from datetime import timedelta

    from app.core.models import User

    owner = uuid.uuid4()
    docs = [uuid.uuid4(), uuid.uuid4(), uuid.uuid4()]
    quotes = [
        "核验片段一：混合检索先做稀疏与稠密融合召回。",
        "核验片段二：交叉编码重排用于进一步校准候选顺序。",
        "核验片段三：独立编译文档的证据原文段落内容。",
    ]
    now = datetime.now(UTC)

    async with db() as session:
        session.add(User(id=owner, username=owner.hex[:16], password_hash=uuid.uuid4().hex, is_admin=True))
        await session.flush()
        made = [_make_doc(d_id, f"doc-{i}.md", q) for i, (d_id, q) in enumerate(zip(docs, quotes, strict=True))]
        for doc, _parse in made:
            doc.owner_id = owner
        session.add_all([doc for doc, _ in made])
        await session.flush()
        session.add_all([parse for _, parse in made])
        session.add_all([
            PublicWikiIngestion(document_id=docs[0], source_hash="c" * 64, status="compiled", updated_at=now),
            PublicWikiIngestion(document_id=docs[1], source_hash="d" * 64, status="failed", updated_at=now - timedelta(minutes=1)),
            PublicWikiIngestion(document_id=docs[2], source_hash="e" * 64, status="pending", updated_at=now - timedelta(minutes=2)),
        ])
        session.add_all([
            PublicWikiPage(
                slug="hub-page", title="中心枢纽词条", category="架构", summary="高连通度枢纽",
                content_md="参考 [[leaf-a|叶子A]] 与 [[leaf-b|叶子B]]。",
                links=["leaf-a", "leaf-b"], source_doc_ids=[str(docs[0])], version=2,
                paragraph_sources=[
                    {"paragraph_index": 1, "document_id": str(docs[0]), "quote": quotes[0]},
                    {"paragraph_index": 2, "document_id": str(docs[0]), "quote": quotes[0]},
                ],
            ),
            PublicWikiPage(
                slug="leaf-a", title="叶子词条 A", category="架构", summary="双向链接到枢纽",
                content_md="回链 [[hub-page|中心枢纽]]。",
                links=["hub-page"], source_doc_ids=[str(docs[0])], version=1,
                paragraph_sources=[{"paragraph_index": 1, "document_id": str(docs[0]), "quote": quotes[0]}],
            ),
            PublicWikiPage(
                slug="leaf-b", title="叶子词条 B", category="工程", summary="第二分类",
                content_md="正文 B",
                links=[], source_doc_ids=[str(docs[1])], version=1,
                paragraph_sources=[{"paragraph_index": 1, "document_id": str(docs[1]), "quote": quotes[1]}],
            ),
            PublicWikiPage(
                slug="isolated-node", title="孤立词条", category="工程", summary="不参与枢纽连边",
                content_md="孤立正文",
                links=[], source_doc_ids=[str(docs[2])], version=1,
                paragraph_sources=[{"paragraph_index": 1, "document_id": str(docs[2]), "quote": quotes[2]}],
            ),
        ])
        session.add_all([
            PublicWikiLog(action="ingest", summary="收录 doc-0", affected_slugs=["hub-page"], actor_id=owner, created_at=now),
            PublicWikiLog(action="manual", summary="修订枢纽", affected_slugs=["hub-page"], actor_id=owner, created_at=now - timedelta(minutes=1)),
            PublicWikiLog(action="lint", summary="巡检报告", affected_slugs=[], actor_id=owner, created_at=now - timedelta(minutes=2)),
        ])
        await session.commit()

    admin_user = SimpleNamespace(id=owner, username="admin", is_admin=True, is_active=True)

    async def override_db():
        async with db() as session:
            yield session

    async def override_user():
        return admin_user

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[operation_user] = override_user
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            idx_page1 = (await client.get(
                "/api/knowledge/wiki/index",
                params={"page": 1, "page_size": 2, "sort": "degree", "include_graph": False},
            )).json()
            assert [p["slug"] for p in idx_page1["pages"]] == ["hub-page", "leaf-a"]
            assert idx_page1["total"] == 4 and idx_page1["has_more"] is True
            assert idx_page1["category_counts"] == {"架构": 2, "工程": 2}
            assert idx_page1["graph"]["nodes"] == [] and idx_page1["graph"]["truncated"] is True

            idx_page2 = (await client.get(
                "/api/knowledge/wiki/index",
                params={"page": 2, "page_size": 2, "sort": "degree", "include_graph": False},
            )).json()
            assert len(idx_page2["pages"]) == 2 and idx_page2["has_more"] is False

            detail = (await client.get("/api/knowledge/wiki/pages/hub-page")).json()
            assert detail["sources"][0]["quote_count"] == 1
            assert detail["sources"][0]["sample_quotes"] == [quotes[0]]

            focus_graph = (await client.get(
                "/api/knowledge/wiki/graph",
                params={"focus_slug": "leaf-a", "limit": 10},
            )).json()
            assert focus_graph["focus_slug"] == "leaf-a"
            assert {n["slug"] for n in focus_graph["nodes"]} == {"leaf-a", "hub-page"}
            assert focus_graph["total_nodes"] == 4 and focus_graph["truncated"] is True

            hub_graph = (await client.get(
                "/api/knowledge/wiki/graph",
                params={"limit": 4},
            )).json()
            assert hub_graph["total_nodes"] == 4
            assert len(hub_graph["nodes"]) == 4

            filtered_logs = (await client.get(
                "/api/knowledge/wiki/logs",
                params={"action": "manual", "ingestion_status": "failed"},
            )).json()
            assert [log["action"] for log in filtered_logs["logs"]] == ["manual"]
            assert filtered_logs["total_logs"] == 1
            assert [ing["status"] for ing in filtered_logs["ingestions"]] == ["failed"]
            assert filtered_logs["ingestion_counts"] == {"compiled": 1, "failed": 1, "pending": 1}

            paged_logs = (await client.get(
                "/api/knowledge/wiki/logs",
                params={"limit": 2, "offset": 0, "ingestion_limit": 2, "ingestion_offset": 0},
            )).json()
            assert len(paged_logs["logs"]) == 2 and paged_logs["total_logs"] == 3 and paged_logs["has_more_logs"] is True
            assert len(paged_logs["ingestions"]) == 2 and paged_logs["total_ingestions"] == 3 and paged_logs["has_more_ingestions"] is True
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_wiki_lint_batches_full_catalog_and_repair_auto_resolves_links(db):
    from sqlalchemy import select

    from app.core.models import User

    owner = uuid.uuid4()
    doc_id = uuid.uuid4()
    async with db() as session:
        session.add(User(id=owner, username=owner.hex[:16], password_hash=uuid.uuid4().hex, is_admin=True))
        await session.flush()
        doc, parse = _make_doc(doc_id, "catalog-seed.md", "足够长的共享公开原文证据片段用于全库巡检与自动修复。")
        doc.owner_id = owner
        session.add(doc)
        await session.flush()
        session.add(parse)
        pages = []
        for idx in range(65):
            cat = "分类A" if idx < 35 else "分类B"
            slug = f"topic-{idx:03d}"
            title = f"主题条目 {idx:03d}"
            # Last page references case/separator variant of topic-000; topic-000 uses title link to last page.
            if idx == 64:
                body = "参考 [[Topic_000|首位主题]] 的说明。"
                links = ["Topic_000"]
            elif idx == 0:
                body = "详见 [[主题条目064|末尾主题]]。"
                links = ["主题条目064"]
            else:
                body = "独立正文内容。"
                links = []
            pages.append(PublicWikiPage(
                slug=slug, title=title, category=cat, summary=f"摘要 {idx}",
                content_md=body, links=links, source_doc_ids=[str(doc_id)], version=1,
                paragraph_sources=[{"paragraph_index": 1, "document_id": str(doc_id),
                                    "quote": "足够长的共享公开原文证据片段用于全库巡检与自动修复。"}],
            ))
        session.add_all(pages)
        session.add(PublicWikiIngestion(document_id=doc_id, source_hash="f" * 64, status="compiled"))
        await session.commit()

    llm = _StubLLM([
        WikiLintPlan(contradictions=[], summary="第一批无问题"),
        WikiLintPlan(contradictions=[WikiLintSemanticFinding(slug="topic-064", issue="末尾词条待补充适用版本")], summary="第二批发现1处待核实"),
        RuntimeError("simulated_batch_error"),
        WikiLintPlan(contradictions=[WikiLintSemanticFinding(slug="topic-064", issue="保留的剩余分片提示")], summary="部分分片成功"),
    ])
    async with db() as session:
        report = await public_wiki_service.lint_wiki(session, use_llm=True, actor_id=owner, llm=llm)
        assert len(llm.calls) == 2
        assert report["semantic_batches_total"] == 2 and report["semantic_batches_failed"] == 0
        assert report["semantic_notes"] == ["第一批无问题", "第二批发现1处待核实"]
        assert "topic-064" in report["semantic_suggestions"]

        partial = await public_wiki_service.lint_wiki(session, use_llm=True, actor_id=owner, llm=llm)
        assert partial["llm_checked"] is True
        assert partial["semantic_batches_total"] == 2 and partial["semantic_batches_failed"] == 1
        assert "1 片跳过" in partial["summary"]
        latest_log = await session.scalar(select(PublicWikiLog).order_by(PublicWikiLog.created_at.desc()).limit(1))
        assert latest_log.details["semantic_batches_total"] == 2
        assert latest_log.details["semantic_batches_failed"] == 1
        assert latest_log.details["semantic_notes"] == ["部分分片成功"]
        assert "contradictions" in latest_log.details

    from app.services.wiki_maintenance import repair_catalog
    async with db() as session:
        repaired = await repair_catalog(session, actor_id=owner, merge_duplicates=True)
        await session.commit()
        assert repaired["repaired_links"] == 2
        assert repaired["unwrapped_links"] == 0
        p0 = await session.get(PublicWikiPage, "topic-000")
        p64 = await session.get(PublicWikiPage, "topic-064")
        assert p0.links == ["topic-064"]
        assert p64.links == ["topic-000"]


@pytest.mark.asyncio
async def test_replace_public_knowledge_document_cleans_stale_quotes_and_requeues_wiki(db, monkeypatch):
    from app.core.models import User
    from app.services import bm25_service as bm25_mod
    from app.services import document_service as document_mod
    from app.services.document_pipeline import parse_blocks
    from app.services.minio_service import minio_service

    owner = uuid.uuid4()
    old_quote = "旧版本原始文档中的过渡说明片段，更新后将被删除。"
    new_quote = "新版本原始文档通过核心抽象与系统调用开销解释隔离机制。"
    stored_objects: dict[str, bytes] = {}
    deleted_keys: list[str] = []

    async def fake_upload(*, document_id, filename, data, content_type="application/octet-stream", version=None):
        key = f"documents/{document_id}/{version}/{filename}" if version else f"documents/{document_id}/{filename}"
        stored_objects[key] = data
        return key

    async def fake_delete(object_key, **_kwargs):
        deleted_keys.append(object_key)
        stored_objects.pop(object_key, None)

    async def fake_embed(texts):
        return [[0.1, 0.2] for _ in texts]

    async def noop_async(*_args, **_kwargs):
        return None

    async def fake_insert(*, chunks, **_kwargs):
        return len(chunks)

    async def parse_fixture(*, data, extension, ocr, max_chars, **_kwargs):
        return await parse_blocks(data, extension, ocr, max_chars=max_chars)

    monkeypatch.setattr(settings, "DOCUMENT_QUEUE_ENABLED", False)
    monkeypatch.setattr(document_mod, "parse_document", parse_fixture)
    monkeypatch.setattr(minio_service, "upload", fake_upload)
    monkeypatch.setattr(minio_service, "delete", fake_delete)
    monkeypatch.setattr(milvus_service, "delete_document", noop_async)
    monkeypatch.setattr(milvus_service, "insert", fake_insert)
    monkeypatch.setattr(bm25_mod.bm25_service, "delete_document", noop_async)
    monkeypatch.setattr(bm25_mod.bm25_service, "add_document", noop_async)
    monkeypatch.setattr(bailian_service, "embed", fake_embed)

    async with db() as session:
        session.add(User(id=owner, username=owner.hex[:16], password_hash=uuid.uuid4().hex, is_admin=True))
        await session.flush()
        doc, parse = _make_doc(uuid.uuid4(), "os-core.md", f"# 旧标题\n\n{old_quote}\n\n{new_quote}")
        doc.owner_id = owner
        doc.minio_object_key = f"documents/{doc.id}/os-core.md"
        doc.file_hash = "oldhash"
        session.add(doc)
        await session.flush()
        session.add(parse)
        # Seed >4 catalog pages so index_block capacity >4 is also exercised.
        extra_docs = []
        for i in range(6):
            pages_doc = PublicWikiPage(
                slug=f"os-neighbor-{i}", title=f"系统调用与抽象 {i}", category="系统",
                summary="进程与内存隔离", content_md="关联内容", source_doc_ids=[str(doc.id)],
                paragraph_sources=[{"paragraph_index": 1, "document_id": str(doc.id), "quote": new_quote}],
            )
            extra_docs.append(pages_doc)
        session.add_all(extra_docs)
        await session.commit()
        doc_id = doc.id

    # Compile v1 first with old_quote and a single-source contradiction.
    v1_llm = _StubLLM([
        WikiIngestPlan(pages=[CompiledWikiPageDraft(
            slug="os-core-page", title="系统核心抽象", category="系统", summary="四个抽象",
            content_md=f"{old_quote}\n\n{new_quote}",
            contradictions=["旧文档未区分容器 cgroup 与物理内存"],
            paragraph_sources=[
                {"paragraph_index": 1, "document_id": str(doc_id), "quote": old_quote},
                {"paragraph_index": 2, "document_id": str(doc_id), "quote": new_quote},
            ],
        )], log_summary="首版编译")
    ])
    async with db() as session:
        await public_wiki_service.compile_document(session, doc_id, actor_id=owner, llm=v1_llm)
        await session.commit()
        # Verify >4 catalog entries are included in prompt index_block.
        assert v1_llm.calls[0]["user_prompt"].count("- os-neighbor-") >= 5

    # Now replace document in-place via HTTP API (removing old_quote cleanly).
    admin_user = SimpleNamespace(id=owner, username="admin", is_admin=True, is_active=True)

    async def override_db():
        async with db() as session:
            yield session

    async def override_user():
        return admin_user

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[operation_user] = override_user
    try:
        updated_md = f"# 新标题\n\n{new_quote}\n\n补充了更清晰的调度路径。\n"
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.put(
                f"/api/documents/{doc_id}/replace",
                files={"file": ("os-core.md", updated_md.encode("utf-8"), "text/markdown")},
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["deduplicated"] is False
            assert body["document"]["id"] == str(doc_id)
            assert body["document"]["visibility"] == "public"
            same = await client.put(
                f"/api/documents/{doc_id}/replace",
                files={"file": ("os-core.md", updated_md.encode("utf-8"), "text/markdown")},
            )
            assert same.status_code == 200 and same.json()["deduplicated"] is True
    finally:
        app.dependency_overrides.clear()

    assert f"documents/{doc_id}/os-core.md" in deleted_keys

    # Re-compilation picks up pending ingestion, drops removed old_quote and stale contradiction.
    async with db() as session:
        ing = await session.get(PublicWikiIngestion, doc_id)
        assert ing.status == "pending" and ing.auto_queued is True
        v2_llm = _StubLLM([
            WikiIngestPlan(pages=[CompiledWikiPageDraft(
                slug="os-core-page", title="系统核心抽象", category="系统", summary="四个抽象与调度",
                content_md=f"{old_quote}\n\n{new_quote}",  # even if draft echoes paragraph 1 text,
                contradictions=[],                         # removed old_quote must NOT be retained!
                paragraph_sources=[],
            )], log_summary="更新重编")
        ])
        res2 = await public_wiki_service.compile_document(session, doc_id, actor_id=owner, llm=v2_llm)
        await session.commit()
        assert res2["skipped"] is False
        updated_page = await session.get(PublicWikiPage, "os-core-page")
        assert updated_page.version == 2
        assert updated_page.contradictions == []
        quotes_kept = [item["quote"] for item in updated_page.paragraph_sources]
        assert old_quote not in quotes_kept and new_quote in quotes_kept


@pytest.mark.asyncio
async def test_compile_all_failed_only_targets_only_failed_ingestions(db):
    from app.core.models import User

    owner, doc_pending, doc_failed = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with db() as session:
        session.add(User(id=owner, username=owner.hex[:16], password_hash=uuid.uuid4().hex, is_admin=True))
        await session.flush()
        d1, p1 = _make_doc(doc_pending, "pending.md", "待处理文档内容。")
        d2, p2 = _make_doc(doc_failed, "failed.md", "失败重试文档内容。")
        d1.owner_id = d2.owner_id = owner
        session.add_all([d1, d2])
        await session.flush()
        session.add_all([p1, p2])
        session.add_all([
            PublicWikiIngestion(document_id=doc_pending, source_hash="1" * 64, status="pending"),
            PublicWikiIngestion(document_id=doc_failed, source_hash="2" * 64, status="failed"),
        ])
        await session.commit()

    admin_user = SimpleNamespace(id=owner, username="admin", is_admin=True, is_active=True)

    async def override_db():
        async with db() as session:
            yield session

    async def override_user():
        return admin_user

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = override_user
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/api/knowledge/wiki/compile-all",
                json={"include_failed": True, "force": False, "failed_only": True},
            )
            assert resp.status_code == 202
            data = resp.json()
            assert data["started"] is True
            assert data["job"]["total"] == 1
    finally:
        app.dependency_overrides.clear()

    async with db() as session:
        ctrl = await session.get(PublicWikiCompileControl, 1)
        assert ctrl.batch["targets"] == [str(doc_failed)]


def test_evidence_candidates_excludes_bibliography_boilerplate():
    from app.services.retrieval_selection import evidence_candidates, reference_only, select_distinct

    ref_chunk = {
        "document_id": "doc-1",
        "content": "章节：SLO / 参考资料\n## 参考资料\n\n- Google SRE Book，含错误预算与不要超额达成。",
    }
    mixed_chunk = {
        "document_id": "doc-1",
        "content": "章节：SLO / 正文\n## 参考资料\n\n- 链接\n\n## 正文补充\n\n错误预算用完后冻结发布。",
    }
    body_chunk = {
        "document_id": "doc-1",
        "content": "章节：SLO / 正文\n## 错误预算\n\n错误预算等于 1 减去 SLO。",
    }
    assert reference_only(ref_chunk["content"]) is True
    assert reference_only(mixed_chunk["content"]) is False
    assert reference_only(body_chunk["content"]) is False
    assert evidence_candidates([ref_chunk, body_chunk]) == [body_chunk]
    assert select_distinct([ref_chunk, body_chunk], top_k=2) == [body_chunk]


def test_limit_wiki_references_blocks_saturated_weak_eviction_and_weak_fill():
    saturated_orig = [
        {"document_id": "d1", "content": f"orig-{i}", "rerank_score": score}
        for i, score in enumerate((0.9998, 0.9996, 0.9994, 0.9992))
    ]
    tangential_wiki = [{"document_id": "d2", "content": "tangential", "rerank_score": 0.8276, "score": 0.8276}]
    distractor_novel = [{"document_id": "d3", "content": "novel", "rerank_score": 0.9772, "score": 0.9772}]
    assert limit_wiki_references(saturated_orig, tangential_wiki, limit=4) == (saturated_orig, [])
    assert limit_wiki_references(saturated_orig, distractor_novel, limit=4) == (saturated_orig, [])

    weak_tail_orig = [
        {"document_id": "d1", "content": f"orig-{i}", "rerank_score": score}
        for i, score in enumerate((0.9953, 0.9840, 0.7240, 0.7170))
    ]
    strong_wiki = [{"document_id": "d4", "content": "gold", "rerank_score": 0.9012, "score": 0.9012}]
    assert limit_wiki_references(weak_tail_orig, strong_wiki, limit=4) == (weak_tail_orig[:3], strong_wiki)

    single_orig = [{"document_id": "nb", "content": "naive-bayes", "rerank_score": 0.8484}]
    wiki_pair = [
        {"document_id": "nb", "content": "laplace", "rerank_score": 0.9969, "score": 0.9969},
        {"document_id": "noise", "content": "shortcut", "rerank_score": 0.2094, "score": 0.2094},
    ]
    assert limit_wiki_references(single_orig, wiki_pair, limit=4) == (single_orig, wiki_pair[:1])


@pytest.mark.asyncio
async def test_search_wiki_context_prunes_distractor_and_strips_trailing_bibliography(monkeypatch):
    import app.services.reranker_service as rr_mod

    session = FakeWikiSession()
    doc_main, doc_noise = uuid.uuid4(), uuid.uuid4()
    main_quote = "拉普拉斯平滑给每个计数加上伪计数，避免未出现词导致整类概率归零。"
    noise_quote = "捷径学习让模型依赖训练集背景特征，单纯加数据不一定修复。"
    d1, p1 = _make_doc(
        doc_main,
        "nb.md",
        f"前置说明\n{main_quote}\n\n## 参考资料\n- scikit-learn 文档：https://example.com",
    )
    d2, p2 = _make_doc(doc_noise, "shortcut.md", f"过拟合表现\n{noise_quote}")
    session.docs[doc_main], session.parses[doc_main] = d1, p1
    session.docs[doc_noise], session.parses[doc_noise] = d2, p2
    session.add(PublicWikiPage(
        slug="nb-laplace", title="朴素贝叶斯", category="机器学习", summary="", content_md="",
        source_doc_ids=[str(doc_main)], needs_rebuild=False,
        paragraph_sources=[
            {"paragraph_index": 1, "document_id": str(doc_main), "quote": main_quote},
            {"paragraph_index": 2, "document_id": str(doc_main), "quote": "## 参考资料\n- scikit-learn"},
        ],
    ))
    session.add(PublicWikiPage(
        slug="shortcut", title="捷径学习", category="机器学习", summary="", content_md="",
        source_doc_ids=[str(doc_noise)], needs_rebuild=False,
        paragraph_sources=[{"paragraph_index": 1, "document_id": str(doc_noise), "quote": noise_quote}],
    ))

    async def fake_embed(_query):
        return [1.0]

    async def fake_milvus(**kwargs):
        if kwargs.get("allowed_document_ids") == [str(doc_main)]:
            return [{"document_id": str(doc_main), "content": main_quote, "score": 0.7}]
        return [
            {"document_id": str(doc_noise), "content": noise_quote, "score": 0.8},
            {"document_id": str(doc_main), "content": main_quote, "score": 0.65},
        ]

    async def fake_rerank(*, query, results, top_k, **_kwargs):
        scored = []
        for item in results:
            score = 0.9969 if item["document_id"] == str(doc_main) else 0.8406
            scored.append({**item, "score": score, "rerank_score": score, "source": "hybrid_reranked"})
        scored.sort(key=lambda row: row["score"], reverse=True)
        return scored[:top_k]

    monkeypatch.setattr(bailian_service, "embed_query", fake_embed)
    monkeypatch.setattr(milvus_service, "search", fake_milvus)
    monkeypatch.setattr(rr_mod.reranker_service, "rerank", fake_rerank)

    hits = await public_wiki_service.search_wiki_context(
        session,
        "训练数据没出现的词导致概率归零如何修",
        max_pages=2,
        original=[{"document_id": str(doc_main), "content": "三种变体对应三种数据类型。"}],
    )
    assert [hit["wiki_slug"] for hit in hits] == ["nb-laplace"]
    assert "## 参考资料" not in hits[0]["content"]
    assert main_quote in hits[0]["content"]


@pytest.mark.asyncio
async def test_search_wiki_context_skips_short_quote_and_expanded_window_overlap(monkeypatch):
    import app.services.reranker_service as rr_mod

    session = FakeWikiSession()
    lead_id, novel_id = uuid.uuid4(), uuid.uuid4()
    orig_body = "## 先分清真假\n这一步能省掉大量无效排查，必须先核对检索 Recall 与追问比例。\n三个问题问完，排查方向就砍掉一半。"
    short_tail = "三个问题问完，排查方向就砍掉一半。"
    lead_doc, lead_parse = _make_doc(
        lead_id,
        "lead.md",
        orig_body + "\n\n## 避免下次\n每次变更都要留档。",
    )
    novel_quote = "想知道问题在哪一侧，把另一侧固定住，交替做两次受控对照才能归因。"
    novel_doc, novel_parse = _make_doc(novel_id, "novel.md", novel_quote)
    session.docs[lead_id], session.parses[lead_id] = lead_doc, lead_parse
    session.docs[novel_id], session.parses[novel_id] = novel_doc, novel_parse
    session.add(PublicWikiPage(
        slug="lead-triage", title="排查", category="检索", summary="", content_md="",
        source_doc_ids=[str(lead_id)], needs_rebuild=False,
        paragraph_sources=[{"paragraph_index": 1, "document_id": str(lead_id), "quote": short_tail}],
    ))
    session.add(PublicWikiPage(
        slug="ab-coupling", title="耦合", category="检索", summary="", content_md="",
        source_doc_ids=[str(novel_id)], needs_rebuild=False,
        paragraph_sources=[{"paragraph_index": 1, "document_id": str(novel_id), "quote": novel_quote}],
    ))

    async def fake_embed(_query):
        return [1.0]

    async def fake_milvus(**kwargs):
        if kwargs.get("allowed_document_ids") == [str(lead_id)]:
            return [{"document_id": str(lead_id), "content": orig_body, "score": 0.9}]
        return [{"document_id": str(novel_id), "content": novel_quote, "score": 0.65}]

    async def fake_rerank(*, query, results, top_k, **_kwargs):
        scored = [
            {**item, "score": 0.90 if item["document_id"] == str(novel_id) else 0.99,
             "rerank_score": 0.90 if item["document_id"] == str(novel_id) else 0.99,
             "source": "hybrid_reranked"}
            for item in results
        ]
        scored.sort(key=lambda row: row["score"], reverse=True)
        return scored[:top_k]

    monkeypatch.setattr(bailian_service, "embed_query", fake_embed)
    monkeypatch.setattr(milvus_service, "search", fake_milvus)
    monkeypatch.setattr(rr_mod.reranker_service, "rerank", fake_rerank)

    hits = await public_wiki_service.search_wiki_context(
        session,
        "如何做两组受控对照分别判断搜索漏料还是模型用错证据",
        max_pages=2,
        original=[{"document_id": str(lead_id), "content": orig_body}],
    )
    assert [hit["wiki_slug"] for hit in hits] == ["ab-coupling"]
