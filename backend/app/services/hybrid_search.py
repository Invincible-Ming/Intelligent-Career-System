"""
Milvus Dense Search + BM25 + RRF + BGE Reranker。
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from typing import Any

from app.core.config import settings
from app.services.bailian import bailian_service
from app.services.bm25_service import bm25_service
from app.services.chunk_context import enrich_results
from app.services.milvus_service import milvus_service
from app.services.reranker_service import reranker_service
from app.services.retrieval_trace import retrieval_stage


class HybridSearchService:
    """混合检索服务。"""

    async def search(
            self,
            *,
            query: str,
            owner_id: str | None = None,
            document_type: str | None = None,
            top_k: int = 5,
            allowed_document_ids: list[str] | None = None,
            public_document_ids: list[str] | None = None,
            enable_reranker: bool | None = None,
            rrf_candidate_k: int | None = None,
    ) -> list[dict[str, Any]]:
        """
        执行：

        Milvus Dense（按 owner_id 标量索引过滤）
        → BM25
        → RRF
        → BGE CrossEncoder
        """

        if allowed_document_ids is not None and not allowed_document_ids:
            return []
        query = query.strip()

        if not query:
            raise ValueError("查询内容不能为空")

        # 两路检索各自多召回一些结果。
        candidate_k = min(
            max(top_k * 2, 10),
            20,
        )

        dense_results, bm25_results = await asyncio.gather(
            self._dense_search(
                query=query,
                owner_id=owner_id,
                document_type=document_type,
                top_k=candidate_k,
                allowed_document_ids=allowed_document_ids,
                public_document_ids=public_document_ids,
            ),
            self._keyword_search(
                query=query,
                owner_id=owner_id,
                document_type=document_type,
                top_k=candidate_k,
                allowed_document_ids=allowed_document_ids,
                public_document_ids=public_document_ids,
            ),
        )

        # RRF 后保留少量候选给 BGE。
        rrf_results = rrf_fusion(
            dense_results=dense_results,
            bm25_results=bm25_results,
            top_k=settings.RERANKER_CANDIDATE_K if rrf_candidate_k is None else rrf_candidate_k,
        )

        if not rrf_results:
            return []

        rerank_enabled = settings.RERANKER_ENABLED if enable_reranker is None else enable_reranker
        if not rerank_enabled:
            return await enrich_results(rrf_results[:top_k])

        async with retrieval_stage('rerank'):
            results = await reranker_service.rerank(
                query=query, results=rrf_results,
                top_k=min(top_k, settings.RERANKER_TOP_K), enabled=rerank_enabled,
            )
        return await enrich_results(results)

    async def _keyword_search(self, **kwargs):
        async with retrieval_stage('keyword'):
            return await bm25_service.search(**kwargs)

    async def _dense_search(
            self,
            *,
            query: str,
            owner_id: str | None = None,
            document_type: str | None,
            top_k: int,
            allowed_document_ids: list[str] | None = None,
            public_document_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """执行 Milvus Dense Search。"""

        async with retrieval_stage('embedding'):
            query_vector = await bailian_service.embed_query(query)
        async with retrieval_stage('vector'):
            return await milvus_service.search(
                query_vector=query_vector, owner_id=owner_id,
                document_type=document_type, top_k=top_k,
                allowed_document_ids=allowed_document_ids,
                public_document_ids=public_document_ids,
            )


def rrf_fusion(
        *,
        dense_results: list[dict[str, Any]],
        bm25_results: list[dict[str, Any]],
        top_k: int,
        rrf_k: int = 60,
) -> list[dict[str, Any]]:
    """按照结果排名执行 Reciprocal Rank Fusion。"""

    fused: dict[str, dict[str, Any]] = {}

    add_ranked_results(
        fused=fused,
        results=dense_results,
        source="dense",
        rrf_k=rrf_k,
    )

    add_ranked_results(
        fused=fused,
        results=bm25_results,
        source="bm25",
        rrf_k=rrf_k,
    )

    ranked = sorted(
        fused.values(),
        key=lambda item: item["rrf_score"],
        reverse=True,
    )

    output: list[dict[str, Any]] = []

    for item in ranked[:top_k]:
        sources = item.pop("_sources")

        output.append(
            {
                "document_id": item["document_id"],
                "document_type": item["document_type"],
                "content": item["content"],
                "score": round(
                    item["rrf_score"],
                    8,
                ),
                "rrf_score": round(
                    item["rrf_score"],
                    8,
                ),
                "source": (
                    "hybrid"
                    if len(sources) > 1
                    else next(iter(sources))
                ),
            }
        )

    return output


def add_ranked_results(
        *,
        fused: dict[str, dict[str, Any]],
        results: list[dict[str, Any]],
        source: str,
        rrf_k: int,
) -> None:
    """添加一路已经排序的召回结果。"""

    for rank, result in enumerate(
            results,
            start=1,
    ):
        key = build_result_key(result)
        score = 1.0 / (rrf_k + rank)

        if key not in fused:
            fused[key] = {
                "document_id": result.get(
                    "document_id",
                    "",
                ),
                "document_type": result.get(
                    "document_type",
                    "",
                ),
                "content": result.get(
                    "content",
                    "",
                ),
                "rrf_score": 0.0,
                "_sources": set(),
            }

        fused[key]["rrf_score"] += score
        fused[key]["_sources"].add(source)


def build_result_key(
        result: dict[str, Any],
) -> str:
    """根据文档 ID 和文本内容去重。"""

    document_id = str(
        result.get("document_id", "")
    )
    content = normalize_content(
        str(result.get("content", ""))
    )

    raw_key = f"{document_id}\n{content}"

    return hashlib.sha1(
        raw_key.encode("utf-8"), usedforsecurity=False,
    ).hexdigest()


def normalize_content(content: str) -> str:
    """统一空白字符。"""

    return re.sub(
        r"\s+",
        " ",
        content,
    ).strip()


hybrid_search_service = HybridSearchService()
