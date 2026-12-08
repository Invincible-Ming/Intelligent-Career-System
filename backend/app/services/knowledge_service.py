"""Knowledge retrieval selected by backend configuration, scoped to a logged-in user."""
from __future__ import annotations

import uuid

from sqlalchemy import select

from app.core.config import settings
from app.core.models import Document
from app.services.document_access import public_document_clause, public_document_ids
from app.services.retrieval_access import readable_results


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
        return "milvus"

    async def search(self, *, session, owner_id: uuid.UUID, query: str,
                     document_type: str | None = None, top_k: int = 5, strategy: str = "hybrid",
                     chat_references: bool = False, public_only: bool = False) -> list[dict]:
        """检索入口：结果统一按总字符预算裁剪后再交给模型或聊天工具。"""
        results = await self._search(
            session=session, owner_id=owner_id, query=query,
            document_type=document_type, top_k=top_k, strategy=strategy,
            chat_references=chat_references, public_only=public_only,
        )
        return fit_content_budget(results, settings.KNOWLEDGE_TOTAL_CONTENT_CHARS)

    async def _search(self, *, session, owner_id: uuid.UUID, query: str,
                      document_type: str | None = None, top_k: int = 5, strategy: str = "hybrid",
                      chat_references: bool = False, public_only: bool = False) -> list[dict]:
        from app.services.hybrid_search import hybrid_search_service
        from app.services.retrieval_trace import retrieval_stage

        owner_id = uuid.UUID(str(owner_id))
        query = query.strip()
        if not query or len(query) > 2000:
            raise ValueError("检索问题应为 1～2000 字符")
        if public_only and document_type not in (None, "knowledge"):
            return []
        if public_only:
            document_type = "knowledge"
        top_k = max(1, min(top_k, 20))

        allowed_ids = None
        indexed_scope = settings.DOCUMENT_QUEUE_ENABLED
        if indexed_scope:
            from app.services.knowledge_index import knowledge_index_service

            allowed_ids = (
                await knowledge_index_service.prepare_search(session, owner_id, document_type, public_only=True)
                if public_only
                else await knowledge_index_service.prepare_search(session, owner_id, document_type)
            )
            if not allowed_ids:
                return []
        else:
            from app.services.document_access import readable_document_clause

            clause = public_document_clause() if public_only else readable_document_clause(owner_id)
            allowed_ids = [str(value) for value in (await session.scalars(select(Document.id).where(
                clause, Document.status == 'ready',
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
            if chat_references:
                params.update(top_k=min(top_k, settings.CHAT_PREFETCH_TOP_K),
                    min_relevance=settings.CHAT_PREFETCH_MIN_SCORE,
                    relevance_ratio=settings.CHAT_PREFETCH_KEEP_RATIO)
            results = await hybrid_search_service.search(**params)
        else:
            raise ValueError("不支持的检索策略")
        # Recheck ownership before any content enters an LLM, including chat tools.
        async with retrieval_stage('permissions'):
            return await readable_results(
                session,
                owner_id,
                results,
                document_type=document_type,
                index_signature=knowledge_index_service.signature() if indexed_scope else None,
                **({"public_only": True} if public_only else {}),
            )


knowledge_service = KnowledgeService()
