"""
Milvus Dense Search + BM25 + RRF + 可配置重排。
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import re
from typing import Any

from app.core.config import settings
from app.services.bailian import bailian_service
from app.services.bm25_service import bm25_service
from app.services.chat_prefetch import select_confident
from app.services.chunk_context import enrich_results
from app.services.milvus_service import milvus_service
from app.services.reranker_service import reranker_service
from app.services.retrieval_selection import evidence_candidates, select_distinct
from app.services.retrieval_trace import record_candidates, retrieval_stage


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
            reranker_top_k: int | None = None,
            rrf_candidate_k: int | None = None,
            recall_k: int | None = None,
            dense_weight: float | None = None,
            bm25_weight: float | None = None,
            overlap_filter: bool | None = None,
            overlap_threshold: float | None = None,
            include_context: bool = True,
            min_relevance: float | None = None,
            relevance_ratio: float = 0,
    ) -> list[dict[str, Any]]:
        """
        执行：

        Milvus Dense（按 owner_id 标量索引过滤）
        → BM25
        → RRF
        → 重排 → 高重叠片段去重
        """

        if allowed_document_ids is not None and not allowed_document_ids:
            return []
        query = query.strip()

        if not query:
            raise ValueError("查询内容不能为空")

        # Recall, fusion and final output have independent budgets. Explicit
        # experiment budgets must not inherit an invisible production cap.
        candidate_k = settings.HYBRID_RECALL_K if recall_k is None else recall_k
        fusion_k = settings.RERANKER_CANDIDATE_K if rrf_candidate_k is None else rrf_candidate_k
        if not 1 <= top_k <= 100 or not 1 <= candidate_k <= 100 or not 1 <= fusion_k <= 100:
            raise ValueError('检索候选数量必须在 1–100 之间')
        candidate_k, fusion_k = max(top_k, candidate_k), max(top_k, fusion_k)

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

        record_candidates('vector', dense_results)
        record_candidates('keyword', bm25_results)
        async with retrieval_stage('fusion'):
            rrf_results = rrf_fusion(
                dense_results=dense_results, bm25_results=bm25_results, top_k=fusion_k,
                dense_weight=settings.HYBRID_RRF_DENSE_WEIGHT if dense_weight is None else dense_weight,
                bm25_weight=settings.HYBRID_RRF_BM25_WEIGHT if bm25_weight is None else bm25_weight,
            )
        record_candidates('fusion', rrf_results)

        if not rrf_results:
            record_candidates('selection', [])
            return []

        rerank_enabled = settings.RERANKER_ENABLED if enable_reranker is None else enable_reranker
        results = rrf_results
        if rerank_enabled:
            async with retrieval_stage('rerank'):
                # Rank the whole fusion pool before selection, so a duplicate
                # among the first five can be replaced by the next candidate.
                results = await reranker_service.rerank(
                    query=query, results=rrf_results, top_k=len(rrf_results), enabled=True,
                )
            record_candidates('rerank', results)
        rerank_limit = settings.RERANKER_TOP_K if reranker_top_k is None else reranker_top_k
        limit = min(top_k, rerank_limit) if rerank_enabled else top_k
        async with retrieval_stage('selection'):
            results = evidence_candidates(results)
            # Only calibrated reranker scores have a relevance cutoff; RRF and
            # BM25 scores are ranking signals with a different scale.
            if rerank_enabled and (min_relevance is not None or relevance_ratio):
                results = select_confident(results, min_score=min_relevance if min_relevance is not None else 0,
                    keep_ratio=relevance_ratio, top_k=len(results))
            results = select_distinct(results, top_k=limit,
                enabled=settings.HYBRID_OVERLAP_FILTER if overlap_filter is None else overlap_filter,
                threshold=settings.HYBRID_OVERLAP_THRESHOLD if overlap_threshold is None else overlap_threshold)
        record_candidates('selection', results)
        return await enrich_results(results, owner_id=owner_id) if include_context and results else results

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
        dense_weight: float = 1.0,
        bm25_weight: float = 1.0,
) -> list[dict[str, Any]]:
    """按照结果排名执行 Reciprocal Rank Fusion。"""

    fused: dict[str, dict[str, Any]] = {}
    if (rrf_k < 1 or any(not math.isfinite(w) or w < 0 for w in (dense_weight, bm25_weight))
            or dense_weight + bm25_weight <= 0):
        raise ValueError('RRF 参数无效：权重须为有限非负数，且不能同时为 0')

    add_ranked_results(
        fused=fused,
        results=dense_results,
        source="dense",
        rrf_k=rrf_k,
        weight=dense_weight,
    )

    add_ranked_results(
        fused=fused,
        results=bm25_results,
        source="bm25",
        rrf_k=rrf_k,
        weight=bm25_weight,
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
        weight: float = 1.0,
) -> None:
    """添加一路已经排序的召回结果。"""

    if weight == 0:
        return
    seen = set()
    for rank, result in enumerate(
            results,
            start=1,
    ):
        key = build_result_key(result)
        if key in seen:
            continue  # Repeated hits from one route must not inflate fusion scores.
        seen.add(key)
        score = weight / (rrf_k + rank)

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
