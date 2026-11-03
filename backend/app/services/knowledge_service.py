"""Knowledge retrieval selected by backend configuration, scoped to a logged-in user."""
from __future__ import annotations

import asyncio
import re
import uuid

from sqlalchemy import select

from app.core.config import settings
from app.core.models import Document, DocumentParse, DocumentSearchIndex, User
from app.services.document_access import public_document_ids, readable_document_clause
from app.services.ima_service import HydrationBudget, ImaUnavailable, ima_service
from app.services.knowledge_policy import knowledge_provider_for


def query_terms(query: str) -> set[str]:
    import jieba

    return {word.casefold() for word in jieba.lcut(query)
            if len(word.strip()) > 1 and re.search(r"\w", word)}


def rank_local_chunks(rows, query: str, top_k: int) -> list[dict]:
    """Bounded keyword matching for local files; never described as vector search."""
    terms = query_terms(query)
    if not terms:
        terms = {query.casefold()}
    matches = []
    for document_id, document_type, filename, chunks, blocks in rows:
        contents = [(c.get("content", ""), c) for c in (chunks or [])]
        if not contents:
            contents = [(b.get("text", ""), b) for b in (blocks or [])]
        for content, meta in contents[:settings.MAX_CHUNKS_PER_DOCUMENT]:
            folded = content.casefold()
            score = sum(term in folded for term in terms) / len(terms)
            if not score:
                continue
            matches.append({"document_id": str(document_id), "document_type": document_type,
                            "content": content[:settings.IMA_MAX_CONTENT_CHARS],
                            "score": score, "source": "local_keyword",
                            "chunk_metadata": {"title": filename, "score_kind": "keyword_coverage",
                                **{key: meta[key] for key in ('page', 'page_start', 'page_end', 'section', 'section_title') if key in meta}}})
    return sorted(matches, key=lambda x: x["score"], reverse=True)[:top_k]


def fit_content_budget(results: list[dict], budget: int) -> list[dict]:
    """按总字符预算均摊正文，短结果让出的余量留给后续条目。

    只裁剪正文，不改排序与条数（预算彻底用尽时才会少返回几条），
    被截断的条目在 chunk_metadata 标记 truncated，避免模型把半句话当完整原文引用。
    """
    if not results or budget <= 0:
        return results
    remaining = budget
    fitted: list[dict] = []
    for index, item in enumerate(results):
        if remaining <= 0:
            break
        content = item.get("content") or ""
        allowance = max(1, remaining // (len(results) - index))
        if len(content) > allowance:
            item = {**item, "content": content[:allowance],
                    "chunk_metadata": {**(item.get("chunk_metadata") or {}), "truncated": True}}
            remaining -= allowance
        else:
            remaining -= len(content)
        fitted.append(item)
    return fitted


class KnowledgeService:
    async def provider(self, session, owner_id):
        if settings.KNOWLEDGE_PROVIDER not in ("subscription", "credits"):
            return settings.KNOWLEDGE_PROVIDER
        user = await session.get(User, owner_id, populate_existing=True)
        if user is None or not user.is_active:
            raise ValueError("账号不存在或已停用")
        return knowledge_provider_for(user)

    async def search(self, *, session, owner_id: uuid.UUID, query: str,
                     document_type: str | None = None, top_k: int = 5, strategy: str = "hybrid") -> list[dict]:
        """检索入口：结果统一按总字符预算裁剪后再交给模型或聊天工具。"""
        results = await self._search(
            session=session, owner_id=owner_id, query=query,
            document_type=document_type, top_k=top_k, strategy=strategy,
        )
        return fit_content_budget(results, settings.KNOWLEDGE_TOTAL_CONTENT_CHARS)

    async def _search(self, *, session, owner_id: uuid.UUID, query: str,
                      document_type: str | None = None, top_k: int = 5, strategy: str = "hybrid") -> list[dict]:
        owner_id = uuid.UUID(str(owner_id))
        query = query.strip()
        if not query or len(query) > 2000:
            raise ValueError("检索问题应为 1～2000 字符")
        top_k = max(1, min(top_k, 20))
        provider = await self.provider(session, owner_id)
        if provider == "ima" and strategy != "hybrid":
            raise ValueError("当前账号使用 ima 检索，请先在知识库页面切换为混合检索")
        if provider == "milvus":
            from app.services.hybrid_search import hybrid_search_service
            from app.services.retrieval_trace import retrieval_stage

            allowed_ids = None
            indexed_scope = settings.KNOWLEDGE_PROVIDER in ("subscription", "credits") or settings.DOCUMENT_QUEUE_ENABLED
            if indexed_scope:
                from app.services.knowledge_index import knowledge_index_service

                allowed_ids = await knowledge_index_service.prepare_search(session, owner_id, document_type)
                if not allowed_ids:
                    return []
            else:
                allowed_ids = [str(value) for value in (await session.scalars(select(Document.id).where(
                    readable_document_clause(owner_id), Document.status == 'ready',
                ))).all()]
                if not allowed_ids:
                    return []
            async with retrieval_stage('scope'):
                published_ids = await public_document_ids(session, document_type=document_type)
            params = {"query": query, "owner_id": str(owner_id), "document_type": document_type,
                      "top_k": top_k, "allowed_document_ids": allowed_ids, "public_document_ids": published_ids}
            if strategy == "dense":
                from app.services.bailian import bailian_service
                from app.services.milvus_service import milvus_service

                params.pop("query")
                results = await milvus_service.search(query_vector=await bailian_service.embed_query(query), **params)
            elif strategy == "bm25":
                from app.services.bm25_service import bm25_service

                results = await bm25_service.search(**params)
            elif strategy == "hybrid":
                if settings.KNOWLEDGE_PROVIDER in ("subscription", "credits"):
                    params["enable_reranker"] = True
                results = await hybrid_search_service.search(**params)
            else:
                raise ValueError("不支持的检索策略")
            # Recheck ownership before any content enters an LLM, including chat tools.
            ids = {uuid.UUID(x["document_id"]) for x in results}
            if not ids:
                return []
            ownership = select(Document.id, Document.filename, Document.visibility).where(
                Document.id.in_(ids), readable_document_clause(owner_id), Document.status == "ready",
            )
            if indexed_scope:
                # Indexes may be invalidated while an external search is in
                # flight. Never return stale hits from failed/pending versions.
                ownership = ownership.join(DocumentSearchIndex, DocumentSearchIndex.document_id == Document.id).where(
                    DocumentSearchIndex.status == "ready",
                    DocumentSearchIndex.signature == knowledge_index_service.signature(),
                )
            if document_type is not None:
                ownership = ownership.where(Document.document_type == document_type)
            async with retrieval_stage('permissions'):
                allowed = {str(identifier): (title, visibility) for identifier, title, visibility
                           in (await session.execute(ownership)).all()}
            return [{**x, 'chunk_metadata': {**(x.get('chunk_metadata') or {}),
                     'title': allowed[x['document_id']][0], 'visibility': allowed[x['document_id']][1]}}
                    for x in results if x['document_id'] in allowed]

        stmt = select(Document.id, Document.document_type, Document.filename,
                      DocumentParse.chunks, DocumentParse.blocks).join(
            DocumentParse, DocumentParse.document_id == Document.id,
        ).where(Document.owner_id == owner_id, Document.status == "ready")
        if document_type is not None:
            stmt = stmt.where(Document.document_type == document_type)
        rows = (await session.execute(stmt.order_by(Document.created_at.desc()).limit(
            settings.MAX_DOCUMENTS_PER_USER))).all()
        local = await asyncio.to_thread(rank_local_chunks, rows, query, top_k)
        remote = []
        if document_type in (None, "knowledge"):
            try:
                remote = await ima_service.search(query=query, owner_id=str(owner_id), top_k=top_k)
            except TimeoutError as exc:
                raise ImaUnavailable("ima 检索超时，请稍后重试") from exc
        # Scores from two providers are not comparable. Interleave in provider rank order.
        ordered = []
        for index in range(max(len(remote), len(local))):
            if index < len(remote):
                ordered.append(remote[index])
            if index < len(local):
                ordered.append(local[index])
        # 先按名次定入选名单，再只为入选的 ima 条目取原文：
        # 否则会出现“下载并解析了几份原文，却被 top_k 截掉”的浪费。
        selected, reserve = ordered[:top_k], ordered[top_k:]
        chosen_remote = [item for item in selected if item["source"] == "ima"]
        if chosen_remote:
            budget = HydrationBudget()
            hydrated = await ima_service.hydrate(
                chosen_remote, query=query, owner_id=str(owner_id), budget=budget,
            )
            kept = {item["document_id"]: item for item in hydrated}
            selected = [kept.get(item["document_id"]) if item["source"] == "ima" else item
                        for item in selected]
            selected = [item for item in selected if item is not None]
            # 优先使用已有正文的本地结果和远端摘要，再考虑需要获取原文的候选。
            # 两组内部保留原排名；所有补位共用初选的次数和时间预算。
            ready, pending = [], []
            for item in reserve:
                needs = item["source"] == "ima" and (item.get("chunk_metadata") or {}).get("needs_hydration")
                (pending if needs else ready).append(item)
            for item in ready + pending:
                if len(selected) >= top_k:
                    break
                if item["source"] == "ima":
                    selected.extend(await ima_service.hydrate(
                        [item], query=query, owner_id=str(owner_id), budget=budget,
                    ))
                else:
                    selected.append(item)
        return selected[:top_k]


knowledge_service = KnowledgeService()
