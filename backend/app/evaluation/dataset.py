"""
测试数据集模型。
"""

from __future__ import annotations

import hashlib

from pydantic import BaseModel, Field, model_validator


class AlternativeEvidence(BaseModel):
    """An independently sufficient source passage accepted for a question."""

    source_article: str = Field(min_length=1)
    source_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    passage: str = Field(min_length=20, max_length=2000)
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    excerpt_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')

    @model_validator(mode='after')
    def validate_excerpt(self):
        if self.end_line < self.start_line or hashlib.sha256(self.passage.encode()).hexdigest() != self.excerpt_sha256:
            raise ValueError('替代证据行号或摘录指纹无效')
        return self


class TestCase(BaseModel):
    """单个测试用例。"""

    query: str = Field(min_length=1, description="查询问题")
    ground_truth: str = Field(min_length=1, description="参考答案")
    reference_contexts: list[str] = Field(
        default_factory=list,
        description="参考上下文（用于 Context Recall 评测）",
    )
    alternative_evidence: list[AlternativeEvidence] = Field(default_factory=list)
    document_type: str | None = Field(
        default=None,
        description="文档类型过滤",
    )
    metadata: dict = Field(
        default_factory=dict,
        description="额外元数据",
    )


class TestDataset(BaseModel):
    """测试数据集。"""

    name: str = Field(description="数据集名称")
    description: str = Field(default="", description="数据集描述")
    required_document_scope: str | None = None
    reference_status: str = "unspecified"
    test_cases: list[TestCase] = Field(
        min_length=1,
        description="测试用例列表",
    )

    @property
    def size(self) -> int:
        """数据集大小。"""
        return len(self.test_cases)
