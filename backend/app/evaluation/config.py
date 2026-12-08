"""
评测配置模型。
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.prompts import DEFAULT_REFLECTION_FOCUS


class SearchConfig(BaseModel):
    """检索配置。"""

    top_k: int = Field(default=5, ge=1, le=20)
    search_mode: Literal["dense", "bm25", "hybrid"] = "hybrid"
    candidate_k: int = Field(default=20, ge=1, le=100)
    fusion_k: int | None = Field(default=None, ge=1, le=100)
    chunk_size: int = Field(default=800, ge=200, le=2000)
    chunk_overlap: int = Field(default=100, ge=0, le=500)
    enable_reranker: bool = True
    reranker_top_k: int = Field(default=5, ge=1, le=10)
    pipeline_version: Literal['retrieval-v2'] = 'retrieval-v2'
    rrf_dense_weight: float = Field(default=1, ge=0, le=10, allow_inf_nan=False)
    rrf_bm25_weight: float = Field(default=1, ge=0, le=10, allow_inf_nan=False)
    # Baselines retain their original ranking; explicitly enable this in a
    # variant to measure the change instead of silently altering all groups.
    overlap_filter: bool = False
    overlap_threshold: float = Field(default=0.9, ge=0.5, le=1)
    rerank_min_score: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    rerank_keep_ratio: float = Field(default=0, ge=0, le=1, allow_inf_nan=False)
    context_mode: Literal['raw', 'chat'] = 'raw'
    reference_window: Literal['query', 'prefix'] = 'query'

    @model_validator(mode="after")
    def valid_chunk_overlap(self) -> SearchConfig:
        if self.chunk_overlap >= self.chunk_size:
            raise ValueError("chunk_overlap 必须小于 chunk_size")
        if self.candidate_k < self.top_k:
            raise ValueError("candidate_k 不能小于 top_k")
        if self.rrf_dense_weight + self.rrf_bm25_weight <= 0:
            raise ValueError('RRF 两路权重不能同时为 0')
        if (self.rerank_min_score is not None or self.rerank_keep_ratio) and not self.enable_reranker:
            raise ValueError('最低重排分只适用于启用重排的配置，不能过滤 RRF 或 BM25 分数')
        return self


class ReflectionConfig(BaseModel):
    """反思配置。"""

    enable_reflection: bool = False
    max_iterations: int = Field(default=2, ge=1, le=5)
    reflection_prompt: str = DEFAULT_REFLECTION_FOCUS


class EvaluationConfig(BaseModel):
    """单次评测配置。"""

    name: str = Field(description="配置名称，如 'baseline' 或 'optimized'")
    search: SearchConfig = Field(default_factory=SearchConfig)
    reflection: ReflectionConfig = Field(default_factory=ReflectionConfig)

    model_config = ConfigDict(frozen=True)


class ExperimentConfig(BaseModel):
    """A/B 实验配置。"""

    experiment_name: str = Field(description="实验名称")
    design: Literal['custom', 'retrieval_ablation', 'rerank_ablation', 'wiki_ablation', 'topk_ablation'] = 'custom'
    document_scope: Literal["owner", "public"] = "owner"
    case_limit: int | None = Field(default=None, ge=1, le=100)
    experiment_timeout_seconds: int = Field(default=14400, ge=60, le=86400)
    baseline: EvaluationConfig
    variants: list[EvaluationConfig] = Field(
        default_factory=list,
        description="变体配置列表",
    )
    test_dataset_path: str = Field(
        description="测试数据集路径（JSON）",
    )
    max_concurrency: int = Field(
        default=5,
        ge=1,
        le=20,
        description="最大并发数",
    )
    timeout_seconds: int = Field(
        default=120,
        ge=10,
        le=600,
        description="单个查询超时时间（秒）",
    )

    @property
    def citation_comparison(self) -> bool:
        return self.design in {'wiki_ablation', 'topk_ablation'}

    @model_validator(mode="after")
    def unique_config_names(self) -> ExperimentConfig:
        names = [self.baseline.name, *(item.name for item in self.variants)]
        if len(set(names)) != len(names):
            raise ValueError("基线和变体的配置名称必须唯一")
        if self.citation_comparison:
            base = self.baseline.search
            if (self.document_scope != 'public' or len(self.variants) != 1 or
                    self.baseline.reflection.enable_reflection or
                    self.variants[0].reflection.enable_reflection or base.context_mode != 'chat' or
                    base.reference_window != 'query' or base.search_mode != 'hybrid' or not base.enable_reranker):
                raise ValueError('引用对照要求公共资料、两组使用聊天混合检索与重排，并关闭反思')
            variant = self.variants[0].search
            if self.design == 'wiki_ablation' and (variant != base or base.top_k != 4 or base.reranker_top_k < 4):
                raise ValueError('Wiki 对照要求两组使用同一原文 Top-4 配置')
            if self.design == 'topk_ablation':
                output_fields = {'top_k', 'reranker_top_k'}
                if ((base.top_k, base.reranker_top_k, variant.top_k, variant.reranker_top_k) != (4, 4, 6, 6)
                        or base.model_dump(exclude=output_fields) != variant.model_dump(exclude=output_fields)
                        or (base.fusion_k or base.candidate_k) < 6):
                    raise ValueError('Top-K 对照要求相同候选池与排序，最终输出分别为 4 条和 6 条')
            return self
        if self.design != 'custom':
            groups = [self.baseline, *self.variants]
            expected = {('bm25', False), ('dense', False), ('hybrid', False), ('hybrid', True)}
            switches = [(g.search.search_mode, g.search.enable_reranker) for g in groups]
            if self.design == 'rerank_ablation' and switches != [('hybrid', False), ('hybrid', True)]:
                raise ValueError('重排消融要求以 Hybrid 为基线、Hybrid+重排为变体')
            if self.design == 'retrieval_ablation' and (len(groups) != 4 or set(switches) != expected):
                raise ValueError('检索消融要求 BM25、Dense、Hybrid、Hybrid+重排四组')
            common = None
            for group in groups:
                search = group.search
                if search.context_mode != 'chat' or search.reference_window != 'query':
                    raise ValueError('检索消融必须统一使用 RAG 问题窗口与引用预算')
                if search.rerank_min_score is not None or search.rerank_keep_ratio != 0:
                    raise ValueError('检索消融必须关闭相关性阈值；过滤效果请单独对比')
                if search.reranker_top_k != search.top_k:
                    raise ValueError('检索消融的最终 Top-K 与重排输出上限必须一致')
                policy = {'search': search.model_dump(exclude={'search_mode', 'enable_reranker'}),
                          'reflection': group.reflection.model_dump()}
                if common is not None and policy != common:
                    raise ValueError('检索消融除召回方式和重排开关外，其他参数必须一致')
                common = policy
        return self
