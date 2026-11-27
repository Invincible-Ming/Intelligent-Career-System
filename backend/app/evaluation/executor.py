"""
RAG 查询执行器，支持不同的检索策略和反思机制。
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.limits import BudgetExceeded, bound_history
from app.core.prompts import (
    RAG_ANSWER_SYSTEM_PROMPT,
    RAG_REFLECTION_SYSTEM_PROMPT,
    prompt_data,
)
from app.evaluation.checkpoint import CaseCheckpoint
from app.evaluation.config import EvaluationConfig
from app.evaluation.llm import evaluation_llm
from app.evaluation.scope import normalize_owner_id
from app.services.bailian import bailian_service
from app.services.bm25_service import bm25_service
from app.services.chat_evidence import ChatEvidence
from app.services.chat_prefetch import (
    deduplicate_references,
    fit_reference_message,
    reference_budget,
    select_confident,
    window_reference,
)
from app.services.chunk_context import enrich_results
from app.services.hybrid_search import hybrid_search_service
from app.services.knowledge_index import knowledge_index_service
from app.services.knowledge_service import fit_content_budget
from app.services.milvus_service import milvus_service, validate_document_id
from app.services.reranker_service import reranker_service
from app.services.retrieval_access import readable_results
from app.services.retrieval_context import MAX_REFERENCE_CHARS
from app.services.retrieval_selection import evidence_candidates, select_distinct
from app.services.retrieval_trace import RetrievalTrace, record_candidates, retrieval_stage
from app.services.tool_gateway import normalize

logger = logging.getLogger(__name__)


class RAGExecutor:
    """RAG 查询执行器。"""

    async def execute(
            self,
            *,
            query: str,
            config: EvaluationConfig,
            owner_id: str,
            allowed_document_ids: list[str],
            document_type: str | None = None,
            progress: CaseCheckpoint | None = None,
            public_document_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """
        执行 RAG 查询。
        
        返回格式：
        {
            "answer": "生成的答案",
            "contexts": ["检索到的上下文1", "上下文2"],
            "retrieved_count": 5,
            "reflection_iterations": 0,
        }
        """

        owner_id = normalize_owner_id(owner_id)
        for identifier in allowed_document_ids:
            validate_document_id(identifier)
        # 第一步：检索
        bundle = progress.get('retrieval_bundle') if progress is not None else None
        contexts = progress.get("contexts") if progress is not None and config.search.context_mode == 'raw' else None
        if bundle is not None:
            contexts = bundle['contexts']
        retrieval_stages = progress.get('retrieval_stages') if progress is not None else None
        if contexts is None:
            logger.info("开始检索与重排")
            trace = RetrievalTrace(include_candidates=True)
            with trace.capture():
                bundle = await self._retrieve_bundle(
                    query=query,
                    config=config,
                    owner_id=owner_id,
                    allowed_document_ids=allowed_document_ids,
                    document_type=document_type,
                    public_document_ids=public_document_ids,
                )
                contexts = bundle['contexts']
            retrieval_stages = trace.rows
            if progress is not None:
                progress.save('retrieval_stages', retrieval_stages)
                progress.save('retrieval_bundle', bundle)
                progress.save("contexts", contexts)
        else:
            logger.info("复用进度中已完成的检索与重排")
            if config.search.context_mode == 'chat':
                saved_rows = bundle.get('reference_rows', [])
                async with AsyncSessionLocal() as session:
                    current = await readable_results(session, uuid.UUID(owner_id), saved_rows,
                        allowed_document_ids=allowed_document_ids, document_type=document_type,
                        index_signature=knowledge_index_service.signature())
                if len(current) != len(saved_rows):
                    raise ValueError('缓存引用的文档权限或索引已变化，不能继续生成')

        bundle = bundle or {'contexts': contexts}
        if not contexts:
            return {
                "answer": "抱歉，没有检索到相关信息。",
                "contexts": [],
                "retrieved_count": 0,
                "reflection_iterations": 0,
                "retrieval_stages": retrieval_stages or [],
                'context_delivery': bundle.get('context_delivery'),
            }

        # 第二步：生成答案
        logger.info("检索完成：%d 个上下文，开始生成回答", len(contexts))
        answer = await self._generate_answer(
            query=query,
            contexts=contexts,
        )

        logger.info("回答生成完成")
        reflection_iterations = 0

        # 第三步：反思（如果启用）
        if config.reflection.enable_reflection:
            answer, reflection_iterations = await self._reflect(
                query=query,
                answer=answer,
                contexts=contexts,
                config=config,
            )

        return {
            "answer": answer,
            "contexts": contexts,
            "retrieved_count": len(contexts),
            "reflection_iterations": reflection_iterations,
            "retrieval_stages": retrieval_stages or [],
            'context_delivery': bundle.get('context_delivery'),
        }

    async def _retrieve(
        self, **kwargs,
    ) -> list[str]:
        return (await self._retrieve_bundle(**kwargs))['contexts']

    async def _retrieve_bundle(self, **kwargs):
        rows = await self._retrieve_rows(**kwargs)
        if kwargs['config'].search.context_mode == 'raw':
            return {'contexts': [row['content'] for row in rows if row.get('content')]}
        return await self._chat_context(rows=rows, **kwargs)

    async def _retrieve_rows(
            self,
            *,
            query: str,
            config: EvaluationConfig,
            owner_id: str,
            allowed_document_ids: list[str],
            document_type: str | None,
            public_document_ids: list[str] | None = None,
    ) -> list[dict]:
        """根据配置执行检索。"""

        search_mode = config.search.search_mode
        top_k = config.search.top_k
        if not allowed_document_ids:
            return []
        # Over-retrieve for ranking, but keep the candidate budget comparable
        # across Dense/BM25/Hybrid experiments.
        candidate_k = config.search.candidate_k

        try:
            if search_mode == "dense":
                results = await self._dense_search(
                    query=query,
                    owner_id=owner_id,
                    allowed_document_ids=allowed_document_ids,
                    public_document_ids=public_document_ids,
                    document_type=document_type,
                    top_k=candidate_k,
                )
            elif search_mode == "bm25":
                results = await bm25_service.search(
                    query=query,
                    owner_id=owner_id,
                    allowed_document_ids=allowed_document_ids,
                    public_document_ids=public_document_ids,
                    document_type=document_type,
                    top_k=candidate_k,
                )
            elif search_mode == "hybrid":
                return await hybrid_search_service.search(
                    query=query,
                    owner_id=owner_id,
                    allowed_document_ids=allowed_document_ids,
                    public_document_ids=public_document_ids,
                    document_type=document_type,
                    top_k=top_k,
                    enable_reranker=config.search.enable_reranker,
                    reranker_top_k=config.search.reranker_top_k,
                    rrf_candidate_k=config.search.fusion_k or candidate_k,
                    recall_k=candidate_k,
                    dense_weight=config.search.rrf_dense_weight,
                    bm25_weight=config.search.rrf_bm25_weight,
                    overlap_filter=config.search.overlap_filter,
                    overlap_threshold=config.search.overlap_threshold,
                    min_relevance=config.search.rerank_min_score,
                    relevance_ratio=config.search.rerank_keep_ratio,
                    include_context=False,  # Hydrate only final chat evidence after filtering.
                )
            else:
                raise ValueError(f"不支持的评测检索模式：{search_mode}")

            if config.search.enable_reranker:
                async with retrieval_stage('rerank'):
                    results = await reranker_service.rerank(
                        query=query, results=results,
                        top_k=len(results), enabled=True,
                    )
                record_candidates('rerank', results)
            else:
                record_candidates('vector' if search_mode == 'dense' else 'keyword', results)

            limit = min(top_k, config.search.reranker_top_k) if config.search.enable_reranker else top_k
            results = evidence_candidates(results)
            if config.search.rerank_min_score is not None or config.search.rerank_keep_ratio:
                results = select_confident(results, min_score=config.search.rerank_min_score or 0,
                    keep_ratio=config.search.rerank_keep_ratio, top_k=len(results))
            results = select_distinct(results, top_k=limit, enabled=config.search.overlap_filter,
                                      threshold=config.search.overlap_threshold)
            record_candidates('selection', results)

            return results

        except Exception as exc:
            logger.warning(
                "评测检索失败（mode=%s）：%s",
                search_mode,
                type(exc).__name__,
            )
            raise

    async def _chat_context(self, *, rows, query, config, owner_id, allowed_document_ids,
                            document_type, public_document_ids=None):
        search = config.search
        rows = await enrich_results(rows, owner_id=owner_id) if rows else []
        async with AsyncSessionLocal() as session, retrieval_stage('permissions'):
            rows = await readable_results(session, uuid.UUID(owner_id), rows,
                allowed_document_ids=allowed_document_ids, document_type=document_type,
                index_signature=knowledge_index_service.signature())
        # Same order as the chat tool: service character budget, dedup,
        # window selection, then the complete UTF-8 JSON envelope budget.
        rows = fit_content_budget(rows, settings.KNOWLEDGE_TOTAL_CONTENT_CHARS)
        # Relevance filtering already happened before hydration. All strategies
        # now share rank-preserving dedup/window/budget processing; do not drop
        # BM25/Dense/RRF hits just because they lack a reranker source tag.
        rows = deduplicate_references(rows, top_k=search.top_k)
        rows = [window_reference(row, query, window=search.reference_window) for row in rows]
        tool_result = normalize('search_career_knowledge', {'references': rows, 'found': bool(rows), 'reused': False})
        rows = tool_result.get('references') or []
        prefetch_status = 'unavailable' if tool_result.get('error') else 'found' if rows else 'no_relevant_results'
        # Only retrieval follows production. Keep evaluation's existing answer
        # prompt, model and source/text input schema independent of chat.
        system = RAG_ANSWER_SYSTEM_PROMPT
        bound_history([{'role': 'user', 'content': query}], system)
        budget = reference_budget(system)
        evidence = ChatEvidence()
        payload, fitted = fit_reference_message(query, rows, evidence, max_bytes=budget,
            window=search.reference_window)
        model_payload = prompt_data(question=query, contexts=[
            {'source': index + 1, 'text': row['content']} for index, row in enumerate(fitted)])
        bound_history([{'role': 'user', 'content': model_payload}], system)
        return {'contexts': [row['content'] for row in fitted], 'reference_payload': payload,
            'reference_rows': fitted,
            'system_prompt': system, 'context_delivery': {'mode': 'chat', 'window': search.reference_window,
                'max_reference_chars': MAX_REFERENCE_CHARS, 'min_score': search.rerank_min_score,
                'keep_ratio': search.rerank_keep_ratio, 'budget_bytes': budget,
                'reference_envelope_bytes': len(payload.encode()),
                'generation_input_bytes': len(model_payload.encode()), 'reference_count': len(fitted),
                'sources': evidence.sources, 'prefetch_status': prefetch_status,
                'tool_error': (tool_result.get('error') or {}).get('code'),
                'scope': '仅同步实际 RAG 检索策略与片段处理；回答提示词、输入格式、模型和裁判沿用评测流程。'}}

    async def _dense_search(
            self,
            *,
            query: str,
            owner_id: str,
            allowed_document_ids: list[str],
            document_type: str | None,
            top_k: int,
            public_document_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Dense 向量检索。"""

        query_vector = await bailian_service.embed_query(query)

        return await milvus_service.search(
            query_vector=query_vector,
            owner_id=owner_id,
            allowed_document_ids=allowed_document_ids,
            public_document_ids=public_document_ids,
            document_type=document_type,
            top_k=top_k,
        )

    async def _generate_answer(
            self,
            *,
            query: str,
            contexts: list[str],
    ) -> str:
        """基于检索上下文生成答案。"""

        # Let the runner record a failed case instead of scoring an error
        # message as a successful model answer.
        return await evaluation_llm.chat(
            messages=[
                {"role": "system", "content": RAG_ANSWER_SYSTEM_PROMPT},
                {"role": "user", "content": prompt_data(
                    question=query,
                    contexts=[{"source": i + 1, "text": ctx} for i, ctx in enumerate(contexts)],
                )},
            ],
            temperature=0.3,
        )

    async def _reflect(
            self,
            *,
            query: str,
            answer: str,
            contexts: list[str],
            config: EvaluationConfig,
    ) -> tuple[str, int]:
        """
        反思机制：让模型审查并改进自己的答案。
        返回 (最终答案, 反思次数)。
        """

        reflection_config = config.reflection
        max_iterations = reflection_config.max_iterations
        current_answer = answer
        completed_iterations = 0

        for _ in range(max_iterations):
            completed_iterations += 1
            try:
                improved_answer = await evaluation_llm.chat(
                    messages=[
                        {"role": "system", "content": RAG_REFLECTION_SYSTEM_PROMPT},
                        {
                            "role": "user",
                            "content": prompt_data(
                                question=query, current_answer=current_answer,
                                contexts=[{"source": i + 1, "text": ctx} for i, ctx in enumerate(contexts)],
                                review_focus=reflection_config.reflection_prompt,
                            ),
                        }
                    ],
                    temperature=0.2,
                )

                if not improved_answer.strip():
                    break
                # A changed ending can contain the factual fix; never discard it
                # just because the first 100 characters stayed the same.
                if current_answer.strip() == improved_answer.strip():
                    break

                current_answer = improved_answer

            except BudgetExceeded:
                raise
            except Exception:
                break

        return current_answer, completed_iterations

rag_executor = RAGExecutor()
