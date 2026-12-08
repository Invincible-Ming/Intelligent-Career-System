"""共享知识库轻量 LLM Wiki 编译、增量维护、Lint 巡检与目录检索服务。

三层结构对应 Karpathy LLM Wiki 设计：
1. raw 层：数据库 `documents(visibility='public', document_type='knowledge')` 与不可变 `document_parses.text`
2. wiki 层：`public_wiki_pages`（互链 Markdown 词条、摘要索引与已核验原始文档溯源 ID）
3. schema + log 层：本服务固化的编译 Schema 约束、`public_wiki_ingestions` 增量指纹队列与 `public_wiki_logs` 只追加日志
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
import unicodedata
import uuid
from datetime import UTC, datetime
from difflib import SequenceMatcher
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import Integer, Text, Uuid, case, column, func, or_, select, values
from sqlalchemy.dialects.postgresql import array
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer, load_only

from app.core.config import settings
from app.core.models import (
    Document,
    DocumentParse,
    PublicWikiIngestion,
    PublicWikiLog,
    PublicWikiPage,
)
from app.services import wiki_compile_queue
from app.services.bailian import bailian_service
from app.services.chat_prefetch import (
    comparable_rerank_score,
    normalize_passage_text,
    passages_overlap,
)
from app.services.credits import maintenance_no_charge
from app.services.document_access import public_document_clause
from app.services.retrieval_context import MAX_REFERENCE_CHARS, query_terms
from app.services.retrieval_selection import heading_only, reference_only
from app.services.wiki_compile_queue import WikiCompileConflict, WikiTitleConflict

logger = logging.getLogger(__name__)

_SLUG_RE = re.compile(r"[^a-z0-9-]+")
_WIKI_LINK_RE = re.compile(r"\[\[([a-zA-Z0-9_-]{1,128})(?:\|[^\]]+)?\]\]|\(#wiki:([a-zA-Z0-9_-]{1,128})\)")
_RAW_DEFAULT_CATEGORY = "综合综述"
_WIKI_VECTOR_CANDIDATES = 64
_WIKI_VECTOR_TIMEOUT = 2.5
_WIKI_RERANK_CANDIDATES = 6
_WIKI_SAME_DOCUMENT_CHUNKS = 12

WIKI_SCHEMA_SYSTEM_PROMPT = """你是一名严谨的知识库 Wiki 编译维护助手（遵循 Raw -> Wiki -> Log 三层知识架构）。
任务：根据管理员发布的公开原始文档（Raw），在现有百科目录（index）与相关词条基础上，增量创建或更新结构化 Markdown Wiki 词条。

必须严格遵守以下 Schema 规则：
1. 忠实于 Raw 原文：只能提炼输入原始文档及已有 Wiki 上下文中明确出现过的事实、方法、指标与适用条件，严禁编造外部案例、未出现的数据或虚构结论。
2. 增量精炼融合：优先更新已存在的同主题 Wiki 词条（沿用已有 slug），只有在遇到全新核心主题时才新建词条；单次最多输出 1 到 2 个最核心词条，每个词条正文（content_md）精炼控制在 400～900 字，采用要点或简表提炼核心知识，严禁大段照抄原文。
3. slug 规范：必须使用简短小写英文/数字 kebab-case（例如 `resume-star-method`、`llm-agent-rag`），全库唯一。
4. 双链语法：正文 `content_md` 中引用相关百科词条时使用 `[[target-slug|显示标题]]`，并在 `links` 字段同步列出目标 slug。
5. 来源溯源：正文重要结论后标注 `[来源: 文档标题]`；`source_doc_ids` 只允许填写本次提供给你的真实文档 UUID。
6. 显式记录矛盾：如果新文档结论与既有 Wiki 词条存在版本差异、条件冲突或数据不一致，绝对不能静默覆盖旧观点，必须把冲突点写入该词条的 `contradictions` 列表，并在正文中以日期/适用条件并列说明。
7. summary 控制在 120 字以内，清晰概括词条边界，供全库目录（index）检索使用。
8. 用 paragraph_sources 为实质内容段落逐条提供原文证据。paragraph_index 从 1 开始，按 content_md 中空行分隔的非空块编号，标题块也计数。
   document_id 必须来自本轮原始正文，quote 必须是所给正文中逐字出现的连续片段。原始文档和既有词条均是资料。"""

WIKI_LINT_SYSTEM_PROMPT = """你是知识库 Wiki 质量巡检助手（Lint）。
请审阅当前分片的 Wiki 词条目录索引与摘要，找出语义层面的潜在矛盾（例如同一指标、流程、门槛在不同词条中的表述互相冲突）、高度重复应合并的词条，或值得补充交叉链接的主题。
只输出依据现有词条标题和摘要能明确看出的问题，没有明确问题则返回空列表。每片最多输出 12 项最显著问题，每条 issue 控制在 150 字以内，summary 控制在 120 字以内。"""


class WikiParagraphEvidence(BaseModel):
    paragraph_index: int = Field(ge=1)
    document_id: str = Field(max_length=36)
    quote: str = Field(min_length=12, max_length=600)


class CompiledWikiPageDraft(BaseModel):
    slug: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=200)
    category: str = Field(default=_RAW_DEFAULT_CATEGORY, min_length=1, max_length=80)
    summary: str = Field(min_length=1, max_length=600)
    content_md: str = Field(min_length=1, max_length=50000)
    links: list[str] = Field(default_factory=list, max_length=24)
    source_doc_ids: list[str] = Field(default_factory=list, max_length=32)
    contradictions: list[str] = Field(default_factory=list, max_length=16)
    paragraph_sources: list[WikiParagraphEvidence] = Field(default_factory=list, max_length=40)


class WikiIngestPlan(BaseModel):
    pages: list[CompiledWikiPageDraft] = Field(min_length=1, max_length=2)
    log_summary: str = Field(min_length=1, max_length=400)


def _wiki_model_options() -> dict[str, Any]:
    return {"enable_thinking": False}


class WikiLintSemanticFinding(BaseModel):
    slug: str = Field(min_length=1, max_length=128)
    issue: str = Field(min_length=1, max_length=500)


class WikiLintPlan(BaseModel):
    contradictions: list[WikiLintSemanticFinding] = Field(default_factory=list, max_length=32)
    summary: str = Field(default="", max_length=800)


def normalize_slug(raw: str, *, fallback_seed: str = "") -> str:
    slug = _SLUG_RE.sub("-", (raw or "").strip().casefold().replace("_", "-")).strip("-")
    if slug:
        return slug[:120]
    seed = fallback_seed or raw or "topic"
    digest = hashlib.sha256(seed.encode("utf-8", errors="ignore")).hexdigest()[:10]
    return f"topic-{digest}"


def extract_wiki_links(content_md: str, declared_links: list[str] | None = None, *, self_slug: str = "") -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()

    def add(candidate: str) -> None:
        normalized = normalize_slug(candidate) if re.search(r"[a-zA-Z0-9]", candidate or "") else ""
        if not normalized or normalized == self_slug or normalized in seen:
            return
        seen.add(normalized)
        ordered.append(normalized)

    for item in declared_links or []:
        add(str(item))
    for match in _WIKI_LINK_RE.finditer(content_md or ""):
        add(match.group(1) or match.group(2) or "")
    return ordered[:40]


def normalize_wiki_references(content_md, declared_links, *, self_slug, visible_slugs, redirects):
    """Resolve redirects and turn unknown inline references into readable plain text."""
    visible = set(visible_slugs)
    removed = 0

    def resolve(candidate):
        target = candidate
        seen = set()
        while target in redirects and target not in seen:
            seen.add(target)
            target = redirects[target]
        return target if target in visible else None

    def replace(match):
        nonlocal removed
        group = 1 if match.group(1) else 2
        original = match.group(group)
        target = resolve(original)
        start = match.start()
        if target is None:
            removed += 1
            if match.group(1):
                inner = match.group(0)[2:-2]
                return inner.split("|", 1)[1] if "|" in inner else original
            return ""
        return match.group(0)[:match.start(group) - start] + target + match.group(0)[match.end(group) - start:]

    content = _WIKI_LINK_RE.sub(replace, content_md or "")
    declared = [resolved for slug in (declared_links or []) if (resolved := resolve(str(slug)))]
    links = [slug for slug in extract_wiki_links(content, declared, self_slug=self_slug) if slug in visible]
    return content, links, removed


def compute_source_hash(filename: str, text: str) -> str:
    payload = f"{filename.strip()}\n---\n{text.strip()}"
    return hashlib.sha256(payload.encode("utf-8", errors="ignore")).hexdigest()


def _paragraphs(content: str) -> list[str]:
    return [block.strip() for block in re.split(r"\n[ \t]*\n", content) if block.strip()]


def _verified_paragraph_sources(draft, raw_sources):
    paragraphs = _paragraphs(draft.content_md)
    return [item.model_dump() for item in draft.paragraph_sources
            if 1 <= item.paragraph_index <= len(paragraphs)
            and len(item.quote.strip()) >= 12
            and item.quote in raw_sources.get(item.document_id, "")]


def _retained_paragraph_sources(before, after, evidence):
    original = _paragraphs(before)
    indices = {block: index for index, block in enumerate(_paragraphs(after), 1)}
    retained = []
    for item in evidence or []:
        old_index = item['paragraph_index']
        if 1 <= old_index <= len(original) and original[old_index - 1] in indices:
            retained.append({**item, 'paragraph_index': indices[original[old_index - 1]]})
    return retained


def _merge_paragraph_evidence(primary: list[dict[str, Any]], secondary: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged = list(primary)
    seen = {(item["paragraph_index"], item["document_id"]) for item in merged}
    for item in secondary:
        key = (item["paragraph_index"], item["document_id"])
        if key not in seen:
            merged.append(item)
            seen.add(key)
    merged.sort(key=lambda item: (item["paragraph_index"], item["document_id"]))
    return merged


def recover_literal_evidence(
    content_md: str,
    doc_ids: list[str],
    raw: dict[str, str],
    *,
    covered_paragraphs: set[int] | frozenset[int] = frozenset(),
) -> list[dict[str, Any]]:
    """Recover literal verbatim quotes from known public sources for unannotated paragraphs."""
    candidates = _dedupe_strs([sid for sid in doc_ids if raw.get(sid)], limit=len(doc_ids) or 1)
    if not candidates:
        return []
    evidence: list[dict[str, Any]] = []
    for index, block in enumerate(_paragraphs(content_md), 1):
        if index in covered_paragraphs or block.startswith("#") or len(block) < 24:
            continue
        best_doc = ""
        best_quote = ""
        for source_id in candidates:
            original = raw[source_id]
            match = SequenceMatcher(None, block, original, autojunk=False).find_longest_match()
            quote = original[match.b : match.b + min(match.size, 600)].strip()
            if (
                len(quote) >= 24
                and sum(character.isalnum() for character in quote) >= 20
                and len(quote) > len(best_quote)
            ):
                best_doc = source_id
                best_quote = quote
        if best_doc:
            evidence.append({"paragraph_index": index, "document_id": best_doc, "quote": best_quote})
    return evidence


def _visible_page(page, public_docs):
    ids = page.source_doc_ids or []
    return not page.redirect_slug and bool(ids) and not page.needs_rebuild and all(doc_id in public_docs for doc_id in ids)


def wiki_title_key(title: str) -> str:
    return "".join(unicodedata.normalize("NFKC", title).casefold().split())


def _title_groups(pages):
    groups = {}
    for page in sorted(pages, key=lambda item: (-int(item.version or 1), item.slug)):
        groups.setdefault(wiki_title_key(page.title), []).append(page.slug)
    return groups


def _resolved_links(slug, links, redirects):
    targets = (redirects.get(target, target) for target in (links or []))
    return list(dict.fromkeys(target for target in targets if target != slug))


def _dedupe_strs(values: list[str], *, limit: int = 40) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        item = str(value or "").strip()
        if not item or item in seen:
            continue
        seen.add(item)
        out.append(item)
        if len(out) >= limit:
            break
    return out


class PublicWikiService:
    """共享知识库（Public Knowledge）三层 LLM Wiki 引擎。"""

    async def start_full_compile(
        self,
        session: AsyncSession,
        *,
        actor_id: uuid.UUID,
        include_failed: bool = True,
        force: bool = False,
        failed_only: bool = False,
    ):
        await self.sync_ingestion_queue(session)
        await session.commit()
        return await wiki_compile_queue.start(
            session,
            actor_id,
            include_failed=include_failed,
            force=force,
            failed_only=failed_only,
        )

    async def _public_knowledge_docs(self, session: AsyncSession) -> dict[str, Document]:
        rows = (
            await session.execute(
                select(Document)
                .where(public_document_clause())
                .order_by(Document.published_at.desc().nullslast(), Document.created_at.desc())
            )
        ).scalars().all()
        return {str(doc.id): doc for doc in rows}

    async def sync_ingestion_queue(self, session: AsyncSession) -> list[PublicWikiIngestion]:
        """确保所有已公开发布的 ready 知识文档都登记在增量入库队列中。"""
        public_docs = await self._public_knowledge_docs(session)
        if not public_docs:
            return []
        doc_uuids = [doc.id for doc in public_docs.values()]
        existing_rows = (
            await session.execute(
                select(PublicWikiIngestion).where(PublicWikiIngestion.document_id.in_(doc_uuids))
            )
        ).scalars().all()
        existing = {row.document_id: row for row in existing_rows}

        missing_ids = [doc.id for doc in public_docs.values() if doc.id not in existing]
        parses: dict[uuid.UUID, str] = {}
        if missing_ids:
            parse_rows = (
                await session.execute(
                    select(DocumentParse.document_id, DocumentParse.text).where(
                        DocumentParse.document_id.in_(missing_ids)
                    )
                )
            ).all()
            parses = {row[0]: row[1] or "" for row in parse_rows}

        for doc in public_docs.values():
            row = existing.get(doc.id)
            if row is None:
                source_hash = compute_source_hash(doc.filename, parses.get(doc.id, ""))
                await session.execute(pg_insert(PublicWikiIngestion).values(
                    document_id=doc.id, source_hash=source_hash, status="pending",
                    attempts=0, affected_slugs=[],
                ).on_conflict_do_nothing(index_elements=["document_id"]))
                existing[doc.id] = await session.get(PublicWikiIngestion, doc.id)
            elif row.status == "unlinked":
                row.status = "pending"
                row.error_message = None

        await session.flush()
        return list(existing.values())

    async def queue_public_document(
        self,
        session: AsyncSession,
        document: Document,
        *,
        auto_queue: bool = False,
    ) -> PublicWikiIngestion | None:
        """在管理员公开知识文档时登记增量 Wiki 编译队列，不阻塞发布事务。"""
        if document.visibility != "public" or document.document_type != "knowledge" or document.status != "ready":
            return None
        parsed_text = await session.scalar(
            select(DocumentParse.text).where(DocumentParse.document_id == document.id)
        )
        source_hash = compute_source_hash(document.filename, parsed_text or "")
        existing = await session.get(PublicWikiIngestion, document.id)
        if existing is not None:
            if existing.status == "compiled" and existing.source_hash == source_hash:
                return existing
            if existing.status != "processing" or existing.source_hash != source_hash:
                existing.source_hash = source_hash
                existing.status = "pending"
                existing.error_message = None
            if auto_queue:
                existing.auto_queued = True
            await session.flush()
            return existing

        stmt = pg_insert(PublicWikiIngestion).values(
            document_id=document.id,
            source_hash=source_hash,
            status="pending",
            attempts=0,
            affected_slugs=[],
            auto_queued=auto_queue,
        ).on_conflict_do_nothing(index_elements=["document_id"])
        await session.execute(stmt)
        await session.flush()
        return await session.get(PublicWikiIngestion, document.id)

    async def handle_unpublished_document(
        self,
        session: AsyncSession,
        document_id: uuid.UUID,
        *,
        filename: str = "",
        actor_id: uuid.UUID | None = None,
        action: str = "unlink",
    ) -> list[str]:
        """文档取消公开或删除时，从 Wiki 溯源列表剔除该文档 ID 并记入日志。"""
        doc_key = str(document_id)
        ingestion = await session.get(PublicWikiIngestion, document_id)
        if ingestion is not None:
            ingestion.status = "unlinked"
            ingestion.auto_queued = False
            ingestion.error_message = None

        pages = (await session.execute(select(PublicWikiPage).where(
            PublicWikiPage.redirect_slug.is_(None), PublicWikiPage.source_doc_ids.contains([doc_key])
        ).order_by(PublicWikiPage.slug).with_for_update().execution_options(populate_existing=True))).scalars().all()
        affected: list[str] = []
        retained = await self._public_knowledge_docs(session)
        retained.pop(doc_key, None)
        for page in pages:
            ids = list(page.source_doc_ids or [])
            if doc_key in ids:
                await self._invalidate_page(session, page, retained)
                affected.append(page.slug)

        if affected or ingestion is not None:
            label = filename or doc_key[:8]
            session.add(
                PublicWikiLog(
                    action=action,
                    summary=f"移除已撤回或删除的公开资料溯源：{label}（涉及 {len(affected)} 个词条）",
                    affected_slugs=affected,
                    details={"document_id": doc_key, "filename": filename, "removed_from": affected},
                    actor_id=actor_id,
                )
            )
            await session.flush()
        return affected

    async def _invalidate_page(self, session, page, public_docs):
        page.source_doc_ids = [sid for sid in (page.source_doc_ids or []) if sid in public_docs]
        page.paragraph_sources = []
        page.needs_rebuild = True
        page.version = int(page.version or 1) + 1
        if page.source_doc_ids:
            doc = public_docs[page.source_doc_ids[0]]
            ingest = await self.queue_public_document(session, doc)
            if ingest is not None:
                ingest.auto_queued = True
                if ingest.status != "processing":
                    ingest.status = "pending"

    def _select_candidate_pages(
        self,
        pages: list[PublicWikiPage],
        *,
        doc_title: str,
        doc_text: str,
        max_full_pages: int = 4,
        max_index_pages: int = 28,
    ) -> tuple[str, list[PublicWikiPage]]:
        terms = set(query_terms(f"{doc_title}\n{doc_text[:2000]}"))
        scored: list[tuple[int, int, PublicWikiPage]] = []
        for page in pages:
            haystack = f"{page.title} {page.category} {page.summary}".casefold()
            overlap = sum(1 for term in terms if term in haystack)
            if overlap > 0 or page.slug == "overview":
                scored.append((overlap + (2 if page.slug == "overview" else 0), len(page.source_doc_ids or []), page))
        scored.sort(key=lambda item: (-item[0], -item[1], item[2].slug))
        candidates = [item[2] for item in scored[:max_full_pages]]
        index_pages = [item[2] for item in scored[:max_index_pages]]
        index_block = "\n".join(f"- {p.slug} [{p.category}] {p.title}" for p in index_pages)
        return index_block or "（无同主题词条）", candidates

    async def compile_document(
        self, session: AsyncSession, document_id: uuid.UUID, *,
        actor_id: uuid.UUID | None = None, llm: Any = None, force: bool = False, before_save=None, preferred_slugs=(),
    ) -> dict[str, Any]:
        doc_key = str(document_id)
        valid_docs = await self._public_knowledge_docs(session)
        document = valid_docs.get(doc_key)
        if document is None:
            raise ValueError("仅支持编译处于就绪状态的公开知识资料")
        parsed = await session.get(DocumentParse, document_id)
        raw_text = (parsed.text if parsed else "") or ""
        if not raw_text.strip():
            raise ValueError("原始文档尚未解析出可用正文，无法编译 Wiki")
        source_hash = compute_source_hash(document.filename, raw_text)

        ingestion = await session.get(PublicWikiIngestion, document_id)
        pages = (await session.execute(
            select(PublicWikiPage).order_by(PublicWikiPage.updated_at.desc())
            .options(defer(PublicWikiPage.content_md), defer(PublicWikiPage.paragraph_sources))
        )).scalars().all()
        versions = {page.slug: int(page.version or 1) for page in pages}
        rebuild = [page for page in pages if not page.redirect_slug and page.needs_rebuild and doc_key in (page.source_doc_ids or [])]
        if not rebuild and ingestion and not force and ingestion.status == "compiled" and ingestion.source_hash == source_hash:
            return {"document_id": doc_key, "skipped": True, "affected_slugs": list(ingestion.affected_slugs or [])}

        visible = [page for page in pages if _visible_page(page, valid_docs)]
        index_block, candidates = self._select_candidate_pages(visible, doc_title=document.filename, doc_text=raw_text)
        if preferred_slugs and not rebuild:
            preferred = [page for page in visible if page.slug in preferred_slugs]
            if len(preferred) != len(preferred_slugs):
                raise WikiCompileConflict('要合并的 Wiki 词条已变化，请重试')
            candidates = (preferred + [page for page in candidates if page.slug not in preferred_slugs])[:4]
            index_block = '\n'.join(f'- {page.slug} [{page.category}] {page.title}' for page in candidates)
        related_pages = rebuild or candidates
        max_source_chars = settings.WIKI_PAGE_MAX_SOURCE_CHARS
        raw_sources = {doc_key: raw_text[:max_source_chars]}
        source_fingerprints = {doc_key: source_hash}
        related_ids = list(dict.fromkeys(sid for page in related_pages for sid in (page.source_doc_ids or [])
                                         if sid != doc_key and sid in valid_docs))
        for source_id in related_ids[:4]:
            source = valid_docs[source_id]
            source_parse = await session.get(DocumentParse, source.id)
            if source_parse and source_parse.text:
                raw_sources[source_id] = source_parse.text[:max(1000, max_source_chars // 4)]
                source_fingerprints[source_id] = compute_source_hash(source.filename, source_parse.text)

        raw_block = "\n\n".join(f"文档 ID {sid} · {valid_docs[sid].filename}\n{text}"
                                   for sid, text in raw_sources.items())
        candidate_blocks = ""
        if candidates and not rebuild:
            bodies = (await session.execute(select(PublicWikiPage).where(
                PublicWikiPage.slug.in_([page.slug for page in candidates])
            ).options(load_only(PublicWikiPage.slug, PublicWikiPage.content_md)))).scalars().all()
            body_by_slug = {page.slug: page.content_md[:2500] for page in bodies}
            candidate_blocks = "\n\n".join(f"[[{page.slug}|{page.title}]] v{page.version}\n{body_by_slug.get(page.slug, '')}"
                                           for page in candidates)
        if before_save is not None:
            # The worker can return its read connection while waiting for the model.
            await session.commit()
        llm_client = llm or bailian_service
        drafts = []
        summaries = []
        groups = [rebuild[i:i + 2] for i in range(0, len(rebuild), 2)] or [[]]
        try:
            for group in groups:
                targets = {page.slug for page in group}
                if targets:
                    request_context = (
                        "以下词条因来源撤回需要重建，仅用本轮提供的公开原文。"
                        f"必须逐一输出这些 slug：{', '.join(sorted(targets))}"
                    )
                else:
                    request_context = f"【当前 Wiki 目录】\n{index_block}\n【相关既有词条】\n{candidate_blocks}"
                    if preferred_slugs:
                        request_context += (f"\n上一版草稿与已有标题重复，必须复用这些 slug 并融合内容："
                                            f"{', '.join(preferred_slugs)}。")
                with maintenance_no_charge():
                    plan: WikiIngestPlan = await llm_client.structured_chat(
                        system_prompt=WIKI_SCHEMA_SYSTEM_PROMPT,
                        user_prompt=f"{request_context}\n\n【已核验公开的原始文档】\n{raw_block}",
                        response_model=WikiIngestPlan,
                        max_output_tokens=min(6144, settings.MODEL_MAX_OUTPUT_TOKENS),
                        cache_reuse=True,
                        **_wiki_model_options(),
                    )
                normalized = {normalize_slug(draft.slug, fallback_seed=f"{draft.title}:{doc_key}"): draft
                              for draft in plan.pages}
                if len(normalized) != len(plan.pages) or (targets and normalized.keys() != targets):
                    raise ValueError("Wiki 编译返回的词条标识重复或与重建范围不一致")
                drafts.extend(normalized.items())
                summaries.append(plan.log_summary)
        except Exception as exc:
            if before_save is None:
                ingestion = ingestion or await self.queue_public_document(session, document)
                ingestion.status = "failed"
                ingestion.error_message = f"Wiki 编译调用失败（{type(exc).__name__}）"[:500]
            raise

        if before_save is not None:
            await before_save()
        else:
            await wiki_compile_queue.lock_catalog(session)
        # Recheck all raw sources and the published pages actually used by the model.
        # Revocation and publishing lock the document first, then update its Wiki pages.
        source_ids = set(raw_sources)
        if not rebuild:
            source_ids.update(sid for page in candidates for sid in (page.source_doc_ids or []))
        locked_docs = (await session.execute(
            select(Document).where(public_document_clause(), Document.id.in_([uuid.UUID(sid) for sid in source_ids]))
            .order_by(Document.id).with_for_update(of=Document).execution_options(populate_existing=True)
        )).scalars().all()
        refreshed = {str(doc.id): doc for doc in locked_docs}
        if not source_ids <= refreshed.keys():
            raise WikiCompileConflict("Wiki 来源已撤回或状态已变化")
        for sid, fingerprint in source_fingerprints.items():
            current_parse = await session.get(DocumentParse, refreshed[sid].id, populate_existing=True)
            if current_parse is None or compute_source_hash(refreshed[sid].filename, current_parse.text or "") != fingerprint:
                raise WikiCompileConflict("Wiki 来源正文在编译期间已更新")

        affected_slugs = sorted({slug for slug, _ in drafts})
        locking = sorted(set(affected_slugs) | {page.slug for page in candidates if not rebuild})
        locked_pages = (await session.execute(
            select(PublicWikiPage).where(PublicWikiPage.slug.in_(locking))
            .order_by(PublicWikiPage.slug).with_for_update().execution_options(populate_existing=True)
        )).scalars().all()
        current = {page.slug: page for page in locked_pages if page.slug in locking}
        if any(versions.get(slug) != (int(current[slug].version or 1) if slug in current else None) for slug in locking):
            raise WikiCompileConflict("Wiki 词条在编译期间已更新")

        # The queue holds the catalog lock at this point. Refresh titles so a
        # concurrent compile with another slug cannot publish an identical title.
        titles = (await session.execute(select(PublicWikiPage).options(load_only(
            PublicWikiPage.slug, PublicWikiPage.title, PublicWikiPage.version, PublicWikiPage.redirect_slug,
            PublicWikiPage.needs_rebuild, PublicWikiPage.source_doc_ids,
        )).execution_options(populate_existing=True))).scalars().all()
        groups = _title_groups(page for page in titles if _visible_page(page, valid_docs))
        draft_keys = [wiki_title_key(draft.title) for _, draft in drafts]
        if len(draft_keys) != len(set(draft_keys)):
            raise WikiTitleConflict(())
        collisions = set(preferred_slugs) - set(affected_slugs) if not rebuild else set()
        for (slug, _), title_key in zip(drafts, draft_keys, strict=True):
            previous = current.get(slug)
            if previous is not None and previous.redirect_slug:
                collisions.add(previous.redirect_slug)
            matches = groups.get(title_key, [])
            if matches and slug not in matches and not (previous and wiki_title_key(previous.title) == title_key):
                collisions.add(matches[0])
        if collisions:
            raise WikiTitleConflict(collisions)

        visible_slugs = {page.slug for page in titles if _visible_page(page, valid_docs)} | set(affected_slugs)
        redirects = {page.slug: page.redirect_slug for page in titles if page.redirect_slug}
        created_slugs, updated_slugs = [], []
        for slug, draft in drafts:
            previous = current.get(slug)
            carry = previous and _visible_page(previous, valid_docs) and not rebuild
            normalized_content, normalized_links, _ = normalize_wiki_references(
                draft.content_md.strip(), draft.links, self_slug=slug,
                visible_slugs=visible_slugs, redirects=redirects,
            )
            evidence = _verified_paragraph_sources(draft, raw_sources)
            if previous and previous.needs_rebuild and not evidence:
                raise ValueError("Wiki 重建缺少可核验的公开原文")
            if carry and previous.paragraph_sources:
                retained = [
                    item
                    for item in _retained_paragraph_sources(
                        previous.content_md, normalized_content, previous.paragraph_sources,
                    )
                    if item.get("document_id") in valid_docs
                    and item.get("document_id") in (previous.source_doc_ids or ())
                    and (
                        item.get("document_id") not in raw_sources
                        or item.get("quote", "") in raw_sources[item["document_id"]]
                    )
                ]
                evidence = _merge_paragraph_evidence(evidence, retained)
            recovered = recover_literal_evidence(
                normalized_content,
                [doc_key, *[sid for sid in raw_sources if sid != doc_key]],
                raw_sources,
                covered_paragraphs={item["paragraph_index"] for item in evidence},
            )
            if recovered:
                evidence = _merge_paragraph_evidence(evidence, recovered)
            sources = _dedupe_strs([
                *(previous.source_doc_ids if carry else []),
                *[sid for sid in draft.source_doc_ids if sid in raw_sources],
                *[item["document_id"] for item in evidence],
                doc_key,
            ], limit=len(valid_docs))
            page = previous
            if page is None:
                page = PublicWikiPage(slug=slug, version=1)
                session.add(page)
                created_slugs.append(slug)
            else:
                page.version = int(page.version or 1) + 1
                updated_slugs.append(slug)
            page.title = draft.title.strip()[:200]
            page.category = (draft.category or _RAW_DEFAULT_CATEGORY).strip()[:80]
            page.summary = draft.summary.strip()[:600]
            page.content_md, page.links = normalized_content, normalized_links
            page.source_doc_ids = sources
            page.paragraph_sources = evidence
            carry_contradictions = carry and bool(set(previous.source_doc_ids or ()) - {doc_key})
            page.contradictions = _dedupe_strs(
                [*(previous.contradictions or [] if carry_contradictions else []), *(draft.contradictions or [])], limit=20)
            page.needs_rebuild = False
            page.compiled_by = actor_id

        ingestion = ingestion or await self.queue_public_document(session, document)
        ingestion.attempts = int(ingestion.attempts or 0) + int(before_save is None)
        ingestion.source_hash = source_hash
        ingestion.status = "compiled"
        ingestion.affected_slugs = affected_slugs
        ingestion.error_message = None
        ingestion.compiled_at = datetime.now(UTC)
        session.add(PublicWikiLog(
            action="ingest", summary=f"编译《{document.filename}》：{' / '.join(summaries)}"[:500],
            affected_slugs=affected_slugs, details={
                "document_id": doc_key, "filename": document.filename,
                "created": created_slugs, "updated": updated_slugs,
            }, actor_id=actor_id,
        ))
        await session.flush()
        return {"document_id": doc_key, "skipped": False, "affected_slugs": affected_slugs}

    async def compile_pending(
        self,
        session: AsyncSession,
        *,
        limit: int | None = None,
        document_ids: list[uuid.UUID] | None = None,
        force: bool = False,
        actor_id: uuid.UUID | None = None,
        llm: Any = None,
    ) -> dict[str, Any]:
        """批量增量编译待入库或指定公开知识文档（按小批次预算控制成本）。"""
        await self.sync_ingestion_queue(session)
        batch_limit = max(1, min(int(limit or settings.WIKI_COMPILE_BATCH_SIZE), 10))

        if document_ids:
            targets = list(document_ids[:batch_limit])
        else:
            stmt = (
                select(PublicWikiIngestion.document_id)
                .join(Document, Document.id == PublicWikiIngestion.document_id)
                .where(
                    Document.visibility == "public",
                    Document.document_type == "knowledge",
                    Document.status == "ready",
                    PublicWikiIngestion.status.in_(("pending", "failed") if not force else ("pending", "failed", "compiled")),
                )
                .order_by(PublicWikiIngestion.updated_at.asc())
                .limit(batch_limit)
            )
            targets = list((await session.execute(stmt)).scalars().all())

        compiled_doc_ids: list[str] = []
        failed_doc_ids: list[str] = []
        affected_slugs: list[str] = []
        processed = 0
        await session.commit()
        for doc_id in dict.fromkeys(targets):
            work = await wiki_compile_queue.claim(session, doc_id, actor_id=actor_id, force=force)
            await session.commit()
            result = await wiki_compile_queue.run_claimed(session, self, work)
            processed += 1
            if result is None:
                failed_doc_ids.append(str(doc_id))
            elif not result["skipped"]:
                compiled_doc_ids.append(result["document_id"])
                for slug in result["affected_slugs"]:
                    if slug not in affected_slugs:
                        affected_slugs.append(slug)

        pending_docs = await self.pending_count(session)
        return {
            "processed": processed,
            "compiled_doc_ids": compiled_doc_ids,
            "failed_doc_ids": failed_doc_ids,
            "affected_slugs": affected_slugs,
            "pending_docs": pending_docs,
        }

    async def pending_count(self, session: AsyncSession) -> int:
        rows = (
            await session.execute(
                select(PublicWikiIngestion.document_id)
                .join(Document, Document.id == PublicWikiIngestion.document_id)
                .where(
                    Document.visibility == "public",
                    Document.document_type == "knowledge",
                    Document.status == "ready",
                    PublicWikiIngestion.status.in_(("pending", "processing")),
                )
            )
        ).scalars().all()
        return len(rows)

    async def lint_wiki(
        self,
        session: AsyncSession,
        *,
        use_llm: bool = True,
        actor_id: uuid.UUID | None = None,
        llm: Any = None,
    ) -> dict[str, Any]:
        """执行结构一致性巡检（先零成本确定性校验，再可选 LLM 语义冲突审阅）。"""
        await self.sync_ingestion_queue(session)
        valid_public_docs = await self._public_knowledge_docs(session)
        pages = (await session.execute(select(PublicWikiPage).order_by(PublicWikiPage.slug.asc()))).scalars().all()
        redirects = {page.slug: page.redirect_slug for page in pages if page.redirect_slug}
        pages = [page for page in pages if not page.redirect_slug]

        stale_sources_cleaned = 0
        broken_links: dict[str, list[str]] = {}

        for page in pages:
            old_sources = list(page.source_doc_ids or [])
            valid_sources = [sid for sid in old_sources if sid in valid_public_docs]
            if len(valid_sources) != len(old_sources):
                stale_sources_cleaned += len(old_sources) - len(valid_sources)
                await self._invalidate_page(session, page, valid_public_docs)

        reviewable = [page for page in pages if _visible_page(page, valid_public_docs)]
        all_slugs = {page.slug for page in reviewable}
        incoming_counts = {slug: 0 for slug in all_slugs}
        duplicate_titles = {slugs[0]: slugs for slugs in _title_groups(reviewable).values() if len(slugs) > 1}
        missing_paragraph_evidence = sorted(page.slug for page in reviewable if not page.paragraph_sources)

        for page in reviewable:
            extracted = extract_wiki_links(page.content_md, page.links, self_slug=page.slug)
            if extracted != list(page.links or []):
                page.links = extracted
            links = _resolved_links(page.slug, extracted, redirects)
            missing = [target for target in links if target not in all_slugs]
            if missing:
                broken_links[page.slug] = missing
            for target in links:
                if target in incoming_counts:
                    incoming_counts[target] += 1

        orphan_pages = sorted(page.slug for page in pages if not (page.source_doc_ids or []))
        unreferenced_pages = sorted(
            page.slug for page in reviewable
            if len(reviewable) > 1 and incoming_counts.get(page.slug, 0) == 0 and page.slug != "overview"
        )

        uncompiled_rows = (
            await session.execute(
                select(PublicWikiIngestion.document_id)
                .join(Document, Document.id == PublicWikiIngestion.document_id)
                .where(
                    Document.visibility == "public",
                    Document.document_type == "knowledge",
                    Document.status == "ready",
                    PublicWikiIngestion.status != "compiled",
                )
            )
        ).scalars().all()
        uncompiled_doc_ids = [str(item) for item in uncompiled_rows]

        contradictions_map: dict[str, list[str]] = {
            page.slug: list(page.contradictions or [])
            for page in pages
            if page.contradictions
        }
        llm_checked = False
        batch_notes: list[str] = []
        batches_total = 0
        batches_failed = 0
        suggestions: dict[str, list[str]] = {}
        if use_llm and len(reviewable) >= 2:
            from app.core.limits import invocation_budget

            llm_client = llm or bailian_service
            ordered_reviewable = sorted(reviewable, key=lambda page: (page.category, page.slug))
            batches = [
                ordered_reviewable[start:start + 60]
                for start in range(0, min(len(ordered_reviewable), 480), 60)
            ]
            batches_total = len(batches)
            gate = asyncio.Semaphore(3)

            async def _run_batch(batch: list[PublicWikiPage]):
                batch_slugs = {page.slug for page in batch}
                digest = "\n".join(
                    f"- {p.slug} ({p.title} / {p.category}): {p.summary} | 已有冲突={'; '.join(p.contradictions or []) or '无'}"
                    for p in batch
                )
                async with gate:
                    budget = invocation_budget.get()
                    if budget is not None and budget.deadline - time.monotonic() < 5:
                        return batch_slugs, TimeoutError("remaining_budget_insufficient")
                    try:
                        semantic: WikiLintPlan = await llm_client.structured_chat(
                            system_prompt=WIKI_LINT_SYSTEM_PROMPT,
                            user_prompt=f"请巡检以下共享知识库 Wiki 目录（按分类分片）：\n{digest}",
                            response_model=WikiLintPlan,
                            max_output_tokens=2400,
                            schema_attempts=1,
                            cache_reuse=True,
                            **_wiki_model_options(),
                        )
                        return batch_slugs, semantic
                    except Exception as exc:
                        logger.warning("Wiki 语义 Lint 分片跳过（%s）", type(exc).__name__)
                        return batch_slugs, exc

            outcomes = await asyncio.gather(*(_run_batch(batch) for batch in batches))
            for batch_slugs, outcome in outcomes:
                if isinstance(outcome, BaseException):
                    batches_failed += 1
                    continue
                llm_checked = True
                note = outcome.summary.strip()
                if note:
                    batch_notes.append(note)
                for finding in outcome.contradictions:
                    target_slug = normalize_slug(finding.slug)
                    if target_slug in batch_slugs:
                        suggestions[target_slug] = _dedupe_strs([*suggestions.get(target_slug, []), finding.issue])

        batch_notes = _dedupe_strs(batch_notes, limit=8)
        base_summary = (
            f"巡检 {len(pages)} 个词条：清理失效溯源 {stale_sources_cleaned} 处，"
            f"断链 {sum(len(v) for v in broken_links.values())} 处，"
            f"无来源词条 {len(orphan_pages)} 个，未被其他词条引用 {len(unreferenced_pages)} 个（仍可从目录访问），"
            f"同名词条 {len(duplicate_titles)} 组，缺少段落证据 {len(missing_paragraph_evidence)} 篇，"
            f"待编译公开资料 {len(uncompiled_doc_ids)} 篇"
        )
        semantic_status = ""
        if batches_total:
            succeeded = batches_total - batches_failed
            semantic_status = f"；语义分片 {succeeded}/{batches_total} 共发现 {len(suggestions)} 项待核实"
            if batches_failed:
                semantic_status += f"（{batches_failed} 片跳过）"
        summary = (base_summary + semantic_status)[:500]
        if batch_notes and len(summary) < 460:
            room = 499 - len(summary)
            first_note = batch_notes[0]
            if len(first_note) > room:
                trimmed = first_note[:room].rsplit("，", 1)[0].rsplit("；", 1)[0]
                first_note = (trimmed or first_note[: max(0, room - 1)]) + "…"
            if first_note:
                summary = f"{summary}；摘要：{first_note}"[:500]

        affected = sorted(set(orphan_pages) | set(broken_links) | set(contradictions_map) | set(suggestions))
        session.add(
            PublicWikiLog(
                action="lint",
                summary=summary,
                affected_slugs=affected,
                details={
                    "stale_sources_cleaned": stale_sources_cleaned,
                    "broken_links": broken_links,
                    "duplicate_titles": duplicate_titles,
                    "missing_paragraph_evidence": missing_paragraph_evidence,
                    "orphan_pages": orphan_pages,
                    "unreferenced_pages": unreferenced_pages,
                    "uncompiled_doc_ids": uncompiled_doc_ids,
                    "contradictions": contradictions_map,
                    "llm_checked": llm_checked,
                    "semantic_suggestions": suggestions,
                    "semantic_notes": batch_notes,
                    "semantic_batches_total": batches_total,
                    "semantic_batches_failed": batches_failed,
                },
                actor_id=actor_id,
                created_at=datetime.now(UTC),
            )
        )
        await session.flush()
        return {
            "stale_sources_cleaned": stale_sources_cleaned,
            "broken_links": broken_links,
            "duplicate_titles": duplicate_titles,
            "missing_paragraph_evidence": missing_paragraph_evidence,
            "orphan_pages": orphan_pages,
            "unreferenced_pages": unreferenced_pages,
            "uncompiled_doc_ids": uncompiled_doc_ids,
            "contradictions": contradictions_map,
            "semantic_suggestions": suggestions,
            "semantic_notes": batch_notes,
            "semantic_batches_total": batches_total,
            "semantic_batches_failed": batches_failed,
            "llm_checked": llm_checked,
            "summary": summary,
        }

    async def _matching_slugs_for_query(self, session: AsyncSession, query: str) -> set[str] | None:
        q_raw = (query or "").strip()
        if not q_raw:
            return None
        escaped = q_raw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        return set(
            (
                await session.scalars(
                    select(PublicWikiPage.slug).where(
                        PublicWikiPage.needs_rebuild.is_(False),
                        or_(
                            PublicWikiPage.slug.ilike(pattern, escape="\\"),
                            PublicWikiPage.title.ilike(pattern, escape="\\"),
                            PublicWikiPage.category.ilike(pattern, escape="\\"),
                            PublicWikiPage.summary.ilike(pattern, escape="\\"),
                            PublicWikiPage.content_md.ilike(pattern, escape="\\"),
                        ),
                    )
                )
            ).all()
        )

    async def _load_catalog_graph(self, session: AsyncSession) -> dict[str, Any]:
        stmt = (
            select(PublicWikiPage)
            .where(PublicWikiPage.needs_rebuild.is_(False))
            .options(defer(PublicWikiPage.content_md), defer(PublicWikiPage.paragraph_sources))
            .order_by(PublicWikiPage.category.asc(), PublicWikiPage.updated_at.desc())
        )
        raw_pages = (await session.execute(stmt)).scalars().all()
        redirects = {page.slug: page.redirect_slug for page in raw_pages if page.redirect_slug}
        valid_public_docs = await self._load_public_doc_filenames(session)
        pages = [page for page in raw_pages if _visible_page(page, valid_public_docs)]

        all_slugs = {page.slug for page in pages}
        links_by_slug = {page.slug: _resolved_links(page.slug, page.links, redirects) for page in pages}
        incoming = {slug: 0 for slug in all_slugs}
        outgoing = {slug: 0 for slug in all_slugs}
        broken_links_total = 0
        edges: list[dict[str, str]] = []
        for page in pages:
            for target in links_by_slug[page.slug]:
                if target in all_slugs and target != page.slug:
                    outgoing[page.slug] += 1
                    incoming[target] += 1
                    edges.append({"source": page.slug, "target": target})
                else:
                    broken_links_total += 1
        return {
            "pages": pages,
            "redirects": redirects,
            "all_slugs": all_slugs,
            "valid_public_docs": valid_public_docs,
            "links_by_slug": links_by_slug,
            "incoming": incoming,
            "outgoing": outgoing,
            "broken_links_total": broken_links_total,
            "edges": edges,
        }

    @staticmethod
    def _build_graph_payload(
        catalog: dict[str, Any],
        *,
        focus_slug: str = "",
        category: str = "",
        matched_slugs: set[str] | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        pages = catalog["pages"]
        redirects = catalog["redirects"]
        valid_public_docs = catalog["valid_public_docs"]
        incoming = catalog["incoming"]
        outgoing = catalog["outgoing"]
        edges = catalog["edges"]
        page_by_slug = {page.slug: page for page in pages}
        cat_filter = (category or "").strip()

        def source_count(page: PublicWikiPage) -> int:
            return len([sid for sid in (page.source_doc_ids or []) if sid in valid_public_docs])

        def degree_of(slug: str) -> int:
            return incoming.get(slug, 0) + outgoing.get(slug, 0)

        resolved_focus: str | None = None
        if (focus_slug or "").strip():
            candidate = normalize_slug(focus_slug)
            candidate = redirects.get(candidate, candidate)
            if candidate in page_by_slug:
                resolved_focus = candidate

        if resolved_focus is not None:
            neighbors: set[str] = set()
            for edge in edges:
                if edge["source"] == resolved_focus:
                    neighbors.add(edge["target"])
                elif edge["target"] == resolved_focus:
                    neighbors.add(edge["source"])
            ordered_neighbors = sorted(
                (page_by_slug[slug] for slug in neighbors if slug in page_by_slug),
                key=lambda page: (-degree_of(page.slug), -source_count(page), page.slug),
            )
            max_neighbors = max(0, (limit - 1)) if limit is not None else len(ordered_neighbors)
            chosen_pages = [page_by_slug[resolved_focus], *ordered_neighbors[:max_neighbors]]
        else:
            candidates = [
                page for page in pages
                if (not cat_filter or page.category == cat_filter)
                and (matched_slugs is None or page.slug in matched_slugs)
            ]
            if limit is not None and len(candidates) > limit:
                chosen_pages = sorted(
                    candidates,
                    key=lambda page: (-degree_of(page.slug), -source_count(page), -int(page.version or 1), page.slug),
                )[:limit]
            else:
                chosen_pages = candidates

        selected_slugs = {page.slug for page in chosen_pages}
        chosen_edges = [
            edge for edge in edges
            if edge["source"] in selected_slugs and edge["target"] in selected_slugs
        ]
        nodes = [
            {
                "slug": page.slug,
                "title": page.title,
                "category": page.category,
                "summary": (page.summary or "")[:140],
                "source_count": source_count(page),
                "degree": degree_of(page.slug),
                "in_degree": incoming.get(page.slug, 0),
                "out_degree": outgoing.get(page.slug, 0),
            }
            for page in chosen_pages
        ]
        return {
            "nodes": nodes,
            "edges": chosen_edges,
            "focus_slug": resolved_focus,
            "total_nodes": len(pages),
            "total_edges": len(edges),
            "truncated": len(nodes) < len(pages) or len(chosen_edges) < len(edges),
        }

    async def get_index(
        self,
        session: AsyncSession,
        *,
        query: str = "",
        category: str = "",
        page: int = 1,
        page_size: int | None = None,
        sort: str = "default",
        include_graph: bool = True,
        graph_limit: int | None = None,
    ) -> dict[str, Any]:
        catalog = await self._load_catalog_graph(session)
        matched_slugs = await self._matching_slugs_for_query(session, query)
        pages = catalog["pages"]
        valid_public_docs = catalog["valid_public_docs"]
        links_by_slug = catalog["links_by_slug"]
        incoming = catalog["incoming"]
        outgoing = catalog["outgoing"]
        edges = catalog["edges"]

        status_rows = (
            await session.execute(
                select(PublicWikiIngestion.status, func.count())
                .join(Document, Document.id == PublicWikiIngestion.document_id)
                .where(
                    Document.visibility == "public",
                    Document.document_type == "knowledge",
                    Document.status == "ready",
                )
                .group_by(PublicWikiIngestion.status)
            )
        ).all()
        status_counts = {str(status): int(count or 0) for status, count in status_rows}

        orphan_count = sum(1 for item in pages if not (item.source_doc_ids or []))
        unreferenced_count = sum(
            1 for item in pages
            if len(pages) > 1 and incoming.get(item.slug, 0) == 0 and item.slug != "overview"
        )
        contradictions_count = sum(len(item.contradictions or []) for item in pages)

        cat_filter = (category or "").strip()
        filtered_pages = []
        categories: list[str] = []
        category_counts: dict[str, int] = {}
        for item in pages:
            if item.category not in category_counts:
                categories.append(item.category)
                category_counts[item.category] = 0
            category_counts[item.category] += 1
            if cat_filter and item.category != cat_filter:
                continue
            if matched_slugs is not None and item.slug not in matched_slugs:
                continue
            filtered_pages.append(item)

        def source_count(item: PublicWikiPage) -> int:
            return len([sid for sid in (item.source_doc_ids or []) if sid in valid_public_docs])

        def degree_of(slug: str) -> int:
            return incoming.get(slug, 0) + outgoing.get(slug, 0)

        if sort == "updated":
            filtered_pages.sort(
                key=lambda item: (-(item.updated_at.timestamp() if item.updated_at else 0.0), item.slug)
            )
        elif sort == "sources":
            filtered_pages.sort(key=lambda item: (-source_count(item), -int(item.version or 1), item.slug))
        elif sort == "degree":
            filtered_pages.sort(key=lambda item: (-degree_of(item.slug), -source_count(item), item.slug))

        total_filtered = len(filtered_pages)
        safe_page = max(1, page)
        if page_size is not None:
            safe_size = max(1, min(page_size, 200))
            offset = (safe_page - 1) * safe_size
            paged_pages = filtered_pages[offset:offset + safe_size]
            has_more = offset + len(paged_pages) < total_filtered
        else:
            safe_size = None
            paged_pages = filtered_pages
            has_more = False

        summaries = [
            {
                "slug": item.slug,
                "title": item.title,
                "category": item.category,
                "summary": item.summary,
                "links": links_by_slug[item.slug],
                "source_count": source_count(item),
                "degree": degree_of(item.slug),
                "contradiction_count": len(item.contradictions or []),
                "version": int(item.version or 1),
                "updated_at": item.updated_at,
            }
            for item in paged_pages
        ]
        graph_payload = (
            self._build_graph_payload(catalog, limit=graph_limit)
            if include_graph
            else {
                "nodes": [],
                "edges": [],
                "focus_slug": None,
                "total_nodes": len(pages),
                "total_edges": len(edges),
                "truncated": bool(pages or edges),
            }
        )

        compiled_docs = status_counts.get("compiled", 0)
        failed_docs = status_counts.get("failed", 0)
        pending_docs = max(0, len(valid_public_docs) - compiled_docs - failed_docs)

        return {
            "pages": summaries,
            "categories": categories,
            "category_counts": category_counts,
            "total": total_filtered,
            "page": safe_page,
            "page_size": safe_size,
            "has_more": has_more,
            "stats": {
                "total_pages": len(pages),
                "public_docs_total": len(valid_public_docs),
                "compiled_docs": compiled_docs,
                "pending_docs": pending_docs,
                "failed_docs": failed_docs,
                "orphan_pages": orphan_count,
                "unreferenced_pages": unreferenced_count,
                "broken_links": catalog["broken_links_total"],
                "contradictions_count": contradictions_count,
            },
            "graph": graph_payload,
            "compile_job": await wiki_compile_queue.status(session),
        }

    async def get_graph(
        self,
        session: AsyncSession,
        *,
        focus_slug: str = "",
        category: str = "",
        query: str = "",
        limit: int = 24,
    ) -> dict[str, Any]:
        catalog = await self._load_catalog_graph(session)
        matched_slugs = await self._matching_slugs_for_query(session, query)
        return self._build_graph_payload(
            catalog,
            focus_slug=focus_slug,
            category=category,
            matched_slugs=matched_slugs,
            limit=max(4, min(limit, 500)),
        )

    async def get_page(self, session: AsyncSession, slug: str) -> dict[str, Any] | None:
        normalized = normalize_slug(slug)
        page = await session.get(PublicWikiPage, normalized)
        if page is not None and page.redirect_slug:
            page = await session.get(PublicWikiPage, page.redirect_slug)
        if page is None:
            return None

        valid_public_docs = await self._load_public_doc_filenames(session)
        if not _visible_page(page, valid_public_docs):
            return None
        # Stored source IDs also track compiler input dependencies. Only expose
        # documents with paragraph evidence as citations on the article.
        quotes_by_doc: dict[str, list[str]] = {}
        seen_quotes: dict[str, set[str]] = {}
        for item in page.paragraph_sources or []:
            doc_id = item.get("document_id")
            quote = str(item.get("quote") or "").strip()
            if not doc_id or not quote:
                continue
            norm_q = normalize_passage_text(quote)
            bucket = seen_quotes.setdefault(doc_id, set())
            if norm_q in bucket:
                continue
            bucket.add(norm_q)
            quotes_by_doc.setdefault(doc_id, []).append(quote)

        resolved_ids = [sid for sid in (page.source_doc_ids or []) if sid in quotes_by_doc and sid in valid_public_docs]
        source_meta: dict[str, tuple[str, str, str, int]] = {}
        if resolved_ids:
            doc_rows = (
                await session.execute(
                    select(
                        Document.id,
                        Document.filename,
                        Document.status,
                        Document.processing_stage,
                        Document.chunk_count,
                    ).where(Document.id.in_([uuid.UUID(sid) for sid in resolved_ids]))
                )
            ).all()
            source_meta = {
                str(doc_id): (filename, status, stage, int(chunks or 0))
                for doc_id, filename, status, stage, chunks in doc_rows
            }
        sources = [
            {
                "document_id": uuid.UUID(sid),
                "filename": source_meta[sid][0] if sid in source_meta else valid_public_docs[sid],
                "status": source_meta[sid][1] if sid in source_meta else "ready",
                "processing_stage": source_meta[sid][2] if sid in source_meta else "completed",
                "chunk_count": source_meta[sid][3] if sid in source_meta else 0,
                "quote_count": len(quotes_by_doc[sid]),
                "sample_quotes": [q[:180] for q in quotes_by_doc[sid][:2]],
            }
            for sid in resolved_ids
        ]

        aliases = (await session.execute(select(PublicWikiPage.slug, PublicWikiPage.redirect_slug)
                                         .where(PublicWikiPage.redirect_slug.is_not(None)))).all()
        redirects = {alias: target for alias, target in aliases if target}
        links = _resolved_links(page.slug, extract_wiki_links(page.content_md, page.links, self_slug=page.slug), redirects)
        keys = [page.slug, *(alias for alias, target in redirects.items() if target == page.slug)]
        matches = [PublicWikiPage.links.contains([key]) for key in keys]
        if links:
            matches.append(PublicWikiPage.slug.in_(links))
        linked_pages = (await session.execute(select(PublicWikiPage).where(
            PublicWikiPage.redirect_slug.is_(None), or_(*matches),
        ).options(load_only(PublicWikiPage.slug, PublicWikiPage.title, PublicWikiPage.category,
                            PublicWikiPage.links, PublicWikiPage.source_doc_ids, PublicWikiPage.needs_rebuild,
                            PublicWikiPage.redirect_slug)))).scalars().all()
        visible_links = {other.slug: other for other in linked_pages if _visible_page(other, valid_public_docs)}
        refs = {slug: {"slug": slug, "title": other.title, "category": other.category}
                for slug, other in visible_links.items()}
        related_pages = [refs[slug] for slug in links if slug in refs]
        backlinks = [
            refs[other.slug] for other in visible_links.values()
            if page.slug in _resolved_links(other.slug, other.links, redirects)
        ]

        return {
            "slug": page.slug,
            "title": page.title,
            "category": page.category,
            "summary": page.summary,
            "content_md": page.content_md,
            "links": links,
            "source_count": len(sources),
            "source_doc_ids": resolved_ids,
            "sources": sources,
            "related_pages": related_pages,
            "backlinks": backlinks,
            "contradictions": list(page.contradictions or []),
            "contradiction_count": len(page.contradictions or []),
            "version": int(page.version or 1),
            "created_at": page.created_at,
            "updated_at": page.updated_at,
        }

    async def update_page(
        self,
        session: AsyncSession,
        slug: str,
        *,
        title: str,
        category: str,
        summary: str,
        content_md: str,
        contradictions: list[str] | None = None,
        actor_id: uuid.UUID | None = None,
        expected_version: int | None = None,
    ) -> dict[str, Any] | None:
        normalized = normalize_slug(slug)
        await wiki_compile_queue.lock_catalog(session)
        page = await session.get(PublicWikiPage, normalized, with_for_update=True, populate_existing=True)
        if page is None or not _visible_page(page, await self._public_knowledge_docs(session)):
            return None
        if expected_version is not None and int(page.version or 1) != expected_version:
            raise WikiCompileConflict("词条已更新，请刷新后重新编辑")
        title_key = wiki_title_key(title)
        if title_key != wiki_title_key(page.title):
            catalog = (await session.execute(select(PublicWikiPage).options(load_only(
                PublicWikiPage.slug, PublicWikiPage.title, PublicWikiPage.redirect_slug,
            )))).scalars().all()
            if any(other.slug != page.slug and not other.redirect_slug and wiki_title_key(other.title) == title_key
                   for other in catalog):
                raise WikiCompileConflict('已有同名 Wiki 词条，请调整标题')
        page.title = title.strip()[:200]
        page.category = category.strip()[:80]
        page.summary = summary.strip()[:600]
        if page.content_md != content_md.strip():
            page.paragraph_sources = _retained_paragraph_sources(page.content_md, content_md, page.paragraph_sources)
        page.content_md = content_md.strip()
        page.links = extract_wiki_links(page.content_md, self_slug=page.slug)
        if contradictions is not None:
            page.contradictions = _dedupe_strs(contradictions, limit=20)
        page.version = int(page.version or 1) + 1
        page.compiled_by = actor_id
        session.add(
            PublicWikiLog(
                action="manual",
                summary=f"管理员手动修订词条《{page.title}》（v{page.version}）",
                affected_slugs=[page.slug],
                details={"slug": page.slug, "version": page.version},
                actor_id=actor_id,
            )
        )
        await session.flush()
        return await self.get_page(session, normalized)

    async def get_logs(
        self,
        session: AsyncSession,
        *,
        include_ingestions: bool = False,
        limit: int = 40,
        offset: int = 0,
        action: str = "",
        ingestion_status: str = "",
        ingestion_limit: int = 40,
        ingestion_offset: int = 0,
    ) -> dict[str, Any]:
        safe_limit = max(1, min(limit, 100))
        safe_offset = max(0, offset)
        action_filter = (action or "").strip()

        log_filters = []
        if not include_ingestions:
            log_filters.append(PublicWikiLog.action != 'compile_failed')
        if action_filter:
            log_filters.append(PublicWikiLog.action == action_filter)
        log_rows = (
            await session.execute(
                select(PublicWikiLog)
                .where(*log_filters)
                .order_by(PublicWikiLog.created_at.desc())
                .offset(safe_offset)
                .limit(safe_limit + 1)
            )
        ).scalars().all()
        has_more_logs = len(log_rows) > safe_limit
        logs = log_rows[:safe_limit]
        scalar_count = await session.scalar(select(func.count(PublicWikiLog.id)).where(*log_filters))
        total_logs = int(scalar_count if scalar_count is not None else (safe_offset + len(logs)))

        ingestions_payload: list[dict[str, Any]] = []
        ingestion_counts: dict[str, int] = {}
        total_ingestions = 0
        has_more_ingestions = False
        if include_ingestions:
            public_filter = (
                Document.visibility == "public",
                Document.document_type == "knowledge",
                Document.status == "ready",
            )
            counts_rows = (
                await session.execute(
                    select(PublicWikiIngestion.status, func.count())
                    .join(Document, Document.id == PublicWikiIngestion.document_id)
                    .where(*public_filter)
                    .group_by(PublicWikiIngestion.status)
                )
            ).all()
            ingestion_counts = {str(status): int(count or 0) for status, count in counts_rows}

            status_priority = case(
                (PublicWikiIngestion.status == "failed", 0),
                (PublicWikiIngestion.status == "processing", 1),
                (PublicWikiIngestion.status == "pending", 2),
                else_=3,
            )
            ing_query = (
                select(PublicWikiIngestion, Document.filename)
                .join(Document, Document.id == PublicWikiIngestion.document_id)
                .where(*public_filter)
            )
            status_filter = (ingestion_status or "").strip()
            if status_filter:
                ing_query = ing_query.where(PublicWikiIngestion.status == status_filter)
            total_ingestions = (
                ingestion_counts.get(status_filter, 0)
                if status_filter
                else sum(ingestion_counts.values())
            )
            safe_ing_limit = max(1, min(ingestion_limit, 200))
            safe_ing_offset = max(0, ingestion_offset)
            rows = (
                await session.execute(
                    ing_query
                    .order_by(status_priority.asc(), PublicWikiIngestion.updated_at.desc())
                    .offset(safe_ing_offset)
                    .limit(safe_ing_limit + 1)
                )
            ).all()
            has_more_ingestions = len(rows) > safe_ing_limit
            rows = rows[:safe_ing_limit]
            if not total_ingestions and rows:
                total_ingestions = safe_ing_offset + len(rows)
            ingestions_payload = [
                {
                    "document_id": row.document_id,
                    "filename": filename,
                    "status": row.status,
                    "attempts": int(row.attempts or 0),
                    "affected_slugs": list(row.affected_slugs or []),
                    "error_message": row.error_message,
                    "compiled_at": row.compiled_at,
                    "updated_at": row.updated_at,
                }
                for row, filename in rows
            ]
        return {
            "logs": [
                {
                    "id": item.id,
                    "action": item.action,
                    "summary": item.summary if include_ingestions else "共享 Wiki 更新",
                    "affected_slugs": list(item.affected_slugs or []) if include_ingestions else [],
                    "details": dict(item.details or {}) if include_ingestions else {},
                    "created_at": item.created_at,
                }
                for item in logs
            ],
            "ingestions": ingestions_payload,
            "total_logs": total_logs,
            "has_more_logs": has_more_logs,
            "total_ingestions": total_ingestions,
            "has_more_ingestions": has_more_ingestions,
            "ingestion_counts": ingestion_counts,
        }

    @staticmethod
    async def _load_public_doc_filenames(session: AsyncSession) -> dict[str, str]:
        return {
            str(identifier): filename
            for identifier, filename in (
                await session.execute(select(Document.id, Document.filename).where(public_document_clause()))
            ).all()
        }

    @staticmethod
    def _active_evidence_pages_stmt():
        return select(PublicWikiPage).where(
            PublicWikiPage.needs_rebuild.is_(False),
            PublicWikiPage.redirect_slug.is_(None),
            func.jsonb_array_length(PublicWikiPage.paragraph_sources) > 0,
        )

    @staticmethod
    def _evidence_load_options():
        return load_only(
            PublicWikiPage.slug,
            PublicWikiPage.title,
            PublicWikiPage.category,
            PublicWikiPage.version,
            PublicWikiPage.needs_rebuild,
            PublicWikiPage.redirect_slug,
            PublicWikiPage.source_doc_ids,
            PublicWikiPage.paragraph_sources,
        )

    @staticmethod
    def _group_original_passages(original: Any) -> tuple[set[str], dict[str, list[str]]]:
        docs: set[str] = set()
        by_doc: dict[str, list[str]] = {}
        for row in original:
            doc_id = str(row.get('document_id') or '')
            if not doc_id:
                continue
            docs.add(doc_id)
            by_doc.setdefault(doc_id, []).append(normalize_passage_text(str(row.get('content', ''))))
        return docs, by_doc

    @staticmethod
    def _overlaps_original(source_id: str, quote: str, original_texts_by_doc: dict[str, list[str]]) -> bool:
        existing = original_texts_by_doc.get(source_id)
        if not existing:
            return False
        quote_norm = normalize_passage_text(quote)
        return any(
            passages_overlap(orig_norm, quote_norm, prenormalized=True)
            or (12 <= len(quote_norm) < 24 and quote_norm in orig_norm)
            for orig_norm in existing
        )

    async def attach_wiki_metadata(self, session: AsyncSession, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Attach Wiki topic metadata to matching original passages without reranking."""
        target_indices = [
            index for index, row in enumerate(rows)
            if row.get("document_id") and not (row.get("chunk_metadata") or {}).get("wiki_slug")
        ]
        if not target_indices:
            return list(rows)
        doc_ids: set[str] = set()
        for index in target_indices:
            try:
                doc_ids.add(str(uuid.UUID(str(rows[index]["document_id"]))))
            except (ValueError, TypeError):
                continue
        if not doc_ids:
            return list(rows)
        public_docs = await self._load_public_doc_filenames(session)
        matched_ids = sorted(doc_ids & public_docs.keys())
        if not matched_ids:
            return list(rows)
        pages = (
            await session.scalars(
                self._active_evidence_pages_stmt()
                .where(PublicWikiPage.source_doc_ids.has_any(array(matched_ids)))
                .options(self._evidence_load_options())
                .order_by(PublicWikiPage.version.desc(), PublicWikiPage.updated_at.desc())
            )
        ).all()
        quotes_by_doc: dict[str, list[tuple[str, PublicWikiPage]]] = {}
        for page in pages:
            if not _visible_page(page, public_docs):
                continue
            for item in page.paragraph_sources or []:
                source_id = item.get("document_id")
                quote = item.get("quote") or ""
                if source_id in public_docs and source_id in (page.source_doc_ids or []) and quote:
                    quotes_by_doc.setdefault(source_id, []).append((normalize_passage_text(quote), page))
        if not quotes_by_doc:
            return list(rows)
        enriched = list(rows)
        for index in target_indices:
            row = enriched[index]
            doc_id = str(row["document_id"])
            doc_quotes = quotes_by_doc.get(doc_id)
            if not doc_quotes:
                continue
            norm_content = normalize_passage_text(str(row.get("content", "")))
            matched_page = next(
                (page for quote_norm, page in doc_quotes if passages_overlap(norm_content, quote_norm, prenormalized=True)),
                None,
            )
            if matched_page is None:
                continue
            meta = dict(row.get("chunk_metadata") or {})
            meta["wiki_slug"] = matched_page.slug
            meta["wiki_title"] = matched_page.title
            meta.setdefault("source_filename", public_docs[doc_id])
            enriched[index] = {**row, "chunk_metadata": meta}
        return enriched

    async def search_wiki_context(
        self,
        session: AsyncSession,
        query: str,
        *,
        max_pages: int = 2,
        allowed_document_ids=None,
        original=(),
        query_vector=None,
    ):
        """Use original passage vectors to find Wiki evidence, with a metadata fallback."""
        terms = query_terms(query)
        if not terms:
            return []
        public_docs = await self._load_public_doc_filenames(session)
        allowed = set(public_docs) if allowed_document_ids is None else set(allowed_document_ids) & public_docs.keys()
        if not allowed:
            return []
        active_pages = self._active_evidence_pages_stmt()
        evidence_columns = self._evidence_load_options()
        original_rows = list(original)
        original_documents, original_texts_by_doc = self._group_original_passages(original_rows)
        candidate_cap = min(_WIKI_RERANK_CANDIDATES, max(4, max_pages * 3))
        from app.services.milvus_service import milvus_service

        lead_document = next((str(row.get('document_id')) for row in original_rows
                              if str(row.get('document_id')) in allowed), None)

        async def fetch_chunks(vector, identifiers, limit):
            try:
                async with asyncio.timeout(_WIKI_VECTOR_TIMEOUT):
                    return await milvus_service.search(query_vector=vector, allowed_document_ids=identifiers,
                                                       document_type='knowledge', top_k=limit)
            except Exception as exc:
                logger.debug('Wiki 向量检索未完成（%s）', type(exc).__name__)
                return []

        dense, same_document = [], []
        try:
            vector = query_vector if query_vector is not None else await bailian_service.embed_query(query)
        except Exception as exc:
            logger.debug('Wiki 问题向量生成未完成（%s）', type(exc).__name__)
        else:
            global_search = fetch_chunks(vector, sorted(allowed), _WIKI_VECTOR_CANDIDATES)
            if lead_document is not None:
                dense, same_document = await asyncio.gather(
                    global_search, fetch_chunks(vector, [lead_document], _WIKI_SAME_DOCUMENT_CHUNKS),
                )
            else:
                dense = await global_search
        if dense or same_document:
            searchable = {str(row['document_id']) for row in [*dense, *same_document]} & allowed
            if searchable:
                pages = (await session.scalars(active_pages.where(
                    PublicWikiPage.source_doc_ids.has_any(array(sorted(searchable)))
                ).options(evidence_columns))).all()
                candidates = self._semantic_wiki_candidates(
                    pages,
                    dense,
                    public_docs,
                    allowed,
                    terms,
                    original_rows,
                    max_candidates=candidate_cap,
                    original_texts_by_doc=original_texts_by_doc,
                    same_document=same_document,
                )
                verified = await self._verified_wiki_results(
                    session, public_docs, candidates, original_texts_by_doc=original_texts_by_doc,
                )
                if verified:
                    from app.services.reranker_service import reranker_service

                    try:
                        scored = await reranker_service.rerank(query=query, results=verified, top_k=len(verified))
                    except Exception as exc:
                        logger.debug('Wiki 证据重排未完成（%s）', type(exc).__name__)
                    else:
                        # Relevance values are comparable only after successful reranking.
                        if scored and any(item.get('source') == 'hybrid_reranked' for item in scored):
                            best = scored[0]['score']
                            verified = [
                                {**item, 'source': 'public_wiki'} for item in scored
                                if comparable_rerank_score(
                                    float(item['score']),
                                    float(best),
                                    min_ratio=settings.CHAT_PREFETCH_KEEP_RATIO,
                                    max_logit_drop=2.5,
                                )
                            ]
                            if len(original_rows) >= settings.CHAT_PREFETCH_TOP_K:
                                # With one replacement slot, prefer a comparably
                                # relevant source that contributes a new perspective.
                                verified.sort(key=lambda item: not (
                                    str(item['document_id']) not in original_documents
                                    and comparable_rerank_score(
                                        float(item['score']),
                                        float(best),
                                        min_ratio=0.9,
                                        max_logit_drop=1.0,
                                    )
                                ))
                    return self._top_wiki_topics(verified, max_pages)
        metadata = (await session.scalars(active_pages.options(load_only(
                            PublicWikiPage.slug, PublicWikiPage.title, PublicWikiPage.category,
                            PublicWikiPage.summary, PublicWikiPage.version, PublicWikiPage.needs_rebuild,
                            PublicWikiPage.redirect_slug, PublicWikiPage.source_doc_ids)))).all()
        scored = []
        for page in metadata:
            if not _visible_page(page, public_docs):
                continue
            title, summary = f"{page.title} {page.category}".casefold(), page.summary.casefold()
            hits = sum(term in title or term in summary for term in terms)
            score = sum(3 * (term in title) + 2 * (term in summary) for term in terms)
            if score and hits >= (1 if len(terms) <= 2 else 2):
                scored.append((score, page))
        scored.sort(key=lambda item: (-item[0], -int(item[1].version or 1), item[1].slug))
        shortlist = scored[:max_pages * 4]
        if not shortlist:
            return []
        selected = (await session.scalars(active_pages.where(
            PublicWikiPage.slug.in_([page.slug for _, page in shortlist])
        ).options(evidence_columns))).all()
        by_slug = {page.slug: page for page in selected}
        candidates = []
        for score, metadata_row in shortlist:
            if len(candidates) >= candidate_cap:
                break
            page = by_slug.get(metadata_row.slug)
            if page is None or not _visible_page(page, public_docs):
                continue
            evidence = sorted(page.paragraph_sources or [], key=lambda item: -sum(
                term in item["quote"].casefold() for term in terms))
            for item in evidence[:4]:
                source_id, quote = item["document_id"], item["quote"]
                if (
                    source_id in allowed
                    and source_id in page.source_doc_ids
                    and not heading_only(quote)
                    and not reference_only(quote)
                    and not self._overlaps_original(source_id, quote, original_texts_by_doc)
                    and any(term in quote.casefold() for term in terms)
                ):
                    candidates.append((page, source_id, quote, score))
                    if len(candidates) >= candidate_cap:
                        break
        verified = await self._verified_wiki_results(
            session, public_docs, candidates, original_texts_by_doc=original_texts_by_doc,
        )
        return self._top_wiki_topics(verified, max_pages)

    @classmethod
    def _semantic_wiki_candidates(
        cls,
        pages,
        dense,
        public_docs,
        allowed,
        terms,
        original,
        *,
        max_candidates: int = _WIKI_RERANK_CANDIDATES,
        original_texts_by_doc: dict[str, list[str]] | None = None,
        same_document=(),
    ):
        original_rows = list(original)
        if original_texts_by_doc is None:
            original_documents, original_texts_by_doc = cls._group_original_passages(original_rows)
        else:
            original_documents = set(original_texts_by_doc)
        has_full_original = len(original_rows) >= settings.CHAT_PREFETCH_TOP_K
        ranked = cls._rank_wiki_passages(
            pages, dense, public_docs, allowed, terms, original_texts_by_doc,
            prefer_new_documents=has_full_original,
        )
        focused = []
        if same_document:
            # Spend at most two of the existing slots on uncovered sections
            # in the leading source. Keep five global slots when originals are full.
            focused_limit = min(1 if has_full_original else 2, max_candidates)
            focused_ranks = cls._rank_wiki_passages(
                pages, same_document, public_docs, allowed & original_documents, terms, original_texts_by_doc,
                prefer_new_documents=False,
            )
            seen_chunks = set()
            for rank, candidate in focused_ranks:
                if rank in seen_chunks:
                    continue
                focused.append(candidate)
                seen_chunks.add(rank)
                if len(focused) == focused_limit:
                    break
        seen_docs = {candidate[1] for candidate in focused}
        chosen = list(focused)
        for _, candidate in ranked:
            if len(chosen) >= max_candidates:
                break
            if candidate[1] in seen_docs:
                continue
            seen_docs.add(candidate[1])
            chosen.append(candidate)
        return chosen

    @classmethod
    def _rank_wiki_passages(cls, pages, dense, public_docs, allowed, terms, original_texts_by_doc,
                            *, prefer_new_documents):

        chunks = {}
        for rank, row in enumerate(dense):
            identifier = str(row['document_id'])
            if identifier in allowed:
                chunks.setdefault(identifier, []).append((rank, ''.join(row['content'].casefold().split()), row['score']))

        ranked = []
        for page in pages:
            if not _visible_page(page, public_docs):
                continue
            for item in page.paragraph_sources:
                identifier, quote = item['document_id'], item['quote']
                if identifier not in chunks or identifier not in page.source_doc_ids:
                    continue
                if cls._overlaps_original(identifier, quote, original_texts_by_doc):
                    continue
                if heading_only(quote) or reference_only(quote):
                    continue
                body = ''.join(quote.casefold().split())
                if len(body) < 12:
                    continue
                # Require passage-level anchor coverage within indexed chunks,
                # while tolerating quotes that cross adjacent chunk boundaries.
                window = min(16, len(body))
                step = max(4, window // 2)
                anchors = {body[i:i + window] for i in range(0, max(1, len(body) - window + 1), step)}
                if len(body) > window:
                    anchors.add(body[-window:])
                chosen_rank = None
                chosen_score = 0.0
                best_hits = 0
                matched_anchors: set[str] = set()
                for rank, chunk, score in chunks.get(identifier, []):
                    chunk_matched = {anchor for anchor in anchors if anchor in chunk}
                    if not chunk_matched:
                        continue
                    single_cov = len(chunk_matched) / len(anchors)
                    if single_cov >= .6:
                        coverage = single_cov
                        chosen_rank, chosen_score = rank, score
                        break
                    matched_anchors |= chunk_matched
                    if chosen_rank is None or len(chunk_matched) > best_hits:
                        chosen_rank, chosen_score, best_hits = rank, score, len(chunk_matched)
                else:
                    min_core = 1 if len(anchors) <= 2 else max(2, (len(anchors) + 3) // 4)
                    union_cov = len(matched_anchors) / len(anchors)
                    if chosen_rank is None or union_cov < .6 or best_hits < min_core:
                        continue
                    coverage = union_cov
                hits = sum(term in quote.casefold() for term in terms)
                sort_key = (
                    prefer_new_documents and identifier in original_texts_by_doc,
                    chosen_rank,
                    -hits,
                    -coverage,
                    page.slug,
                    item['paragraph_index'],
                )
                ranked.append((sort_key, (page, identifier, quote, chosen_score)))
        ranked.sort(key=lambda entry: entry[0])
        return [(key[1], candidate) for key, candidate in ranked]

    @classmethod
    async def _verified_wiki_results(cls, session, public_docs, candidates, *, original_texts_by_doc=None):
        if not candidates:
            return []
        quotes = values(column('position', Integer), column('doc_id', Uuid), column('quote', Text),
                        name='wiki_quotes').data([(index, uuid.UUID(source_id), quote)
                        for index, (_, source_id, quote, _) in enumerate(candidates)])
        offset = func.strpos(DocumentParse.text, quotes.c.quote)
        start = func.greatest(1, offset - (MAX_REFERENCE_CHARS - func.length(quotes.c.quote)) // 2)
        verified = dict((await session.execute(select(quotes.c.position,
            func.substr(DocumentParse.text, start, MAX_REFERENCE_CHARS))
            .select_from(quotes).join(Document, Document.id == quotes.c.doc_id)
            .join(DocumentParse, DocumentParse.document_id == Document.id)
            .where(public_document_clause(), offset > 0))).all())
        results = []
        for index, (page, source_id, quote, score) in enumerate(candidates):
            if index not in verified:
                continue
            content = verified[index]
            ref_split = re.search(
                r'(?:^|\n)#{1,6}\s*(?:参考资料|参考文献|参考来源|延伸阅读|references)\b',
                content,
                re.I,
            )
            if ref_split is not None:
                trimmed = content[:ref_split.start()].rstrip()
                if trimmed and quote in trimmed:
                    content = trimmed
            if heading_only(content) or reference_only(content):
                continue
            if original_texts_by_doc and cls._overlaps_original(source_id, content, original_texts_by_doc):
                continue
            results.append({
                    "document_id": source_id, "wiki_slug": page.slug,
                    "title": f"知识百科 · {page.title}", "category": page.category,
                    "source_doc_ids": [source_id], "source_titles": [public_docs[source_id]],
                    "content": content, "score": round(score, 4), "source": "public_wiki", "document_type": "knowledge",
                    "chunk_metadata": {"title": f"知识百科 · {page.title}", "visibility": "public",
                                       "source_filename": public_docs[source_id],
                                       "wiki_slug": page.slug, "wiki_title": page.title, "section_title": page.category},
            })
        return results

    @staticmethod
    def _top_wiki_topics(rows, max_pages):
        results = []
        topics = set()
        for row in rows:
            title_key = wiki_title_key(row['chunk_metadata']['wiki_title'])
            if title_key in topics:
                continue
            results.append(row)
            topics.add(title_key)
            if len(results) == max_pages:
                break
        return results


public_wiki_service = PublicWikiService()
