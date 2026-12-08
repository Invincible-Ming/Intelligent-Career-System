"""
API 请求响应和 Agent 结构化输出模型。
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

from app.core.config import settings
from app.core.task_contracts import TaskBrief


class Schema(BaseModel):
    """Pydantic 公共配置。"""

    model_config = ConfigDict(
        from_attributes=True,
        str_strip_whitespace=True,
        extra="forbid",
    )


# ----------------------------------------------------------------------
# 文档与检索
# ----------------------------------------------------------------------


class DocumentResponse(Schema):
    id: uuid.UUID
    filename: str
    document_type: str
    visibility: Literal['private', 'public'] = 'private'
    published_at: datetime | None = None
    publication_requested: bool = False
    file_hash: str | None = None
    status: str
    processing_stage: str = "completed"
    processing_attempts: int = 0
    chunk_count: int
    error_message: str | None = None
    created_at: datetime | None = None


class DocumentStatusResponse(Schema):
    id: uuid.UUID
    visibility: str = 'private'
    publication_requested: bool = False
    status: str
    processing_stage: str
    processing_attempts: int
    chunk_count: int
    error_message: str | None = None


class DocumentDetailResponse(DocumentResponse):
    size_bytes: int | None = None
    content_type: str | None = None
    preview_available: bool = False


class RenameDocumentRequest(Schema):
    filename: str = Field(min_length=1, max_length=200)


class PublishDocumentRequest(Schema):
    published: bool = Field(strict=True)


class UploadDocumentResponse(Schema):
    """上传结果。

    deduplicated 为 True 表示内容哈希与既有文档相同，已直接复用，
    未重复解析或向量化。
    """

    document: DocumentResponse
    deduplicated: bool = False


class JobDescriptionCreate(Schema):
    """Plain editor input; ownership and document type are always server-owned."""
    company_name: str = Field(default="", max_length=100)
    job_title: str = Field(default="", max_length=100)
    content: str = Field(min_length=1)

    @field_validator("company_name", "job_title")
    @classmethod
    def single_line(cls, value):
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("公司名称和岗位名称只支持单行文本")
        return value

    @field_validator("content", mode="before")
    @classmethod
    def normalize_content(cls, value):
        if not isinstance(value, str):
            return value
        value = value.replace("\r\n", "\n").replace("\r", "\n").strip()
        if len(value) > settings.MAX_DOCUMENT_TEXT_CHARS:
            raise ValueError(f"资料正文不能超过 {settings.MAX_DOCUMENT_TEXT_CHARS} 字符")
        if any((ord(char) < 32 and char not in "\n\t") or ord(char) == 127 for char in value):
            raise ValueError("资料正文包含不支持的控制字符")
        return value


class PastedDocumentCreate(JobDescriptionCreate):
    document_type: Literal["resume", "job_description", "knowledge"] | None = None
    title: str = Field(default="", max_length=100)


class DocumentTextResponse(Schema):
    id: uuid.UUID
    filename: str
    content: str
    truncated: bool = False


class SearchRequest(Schema):
    query: str = Field(min_length=1, max_length=2000)
    document_type: Literal["resume", "job_description", "knowledge"] | None = None
    top_k: int = Field(default=5, ge=1, le=20)


class SearchResult(Schema):
    document_id: str
    document_type: str
    content: str
    score: float
    source: str = "dense"
    rrf_score: float | None = None
    rerank_score: float | None = None
    reranker: Literal['bge', 'qwen'] | None = None
    chunk_metadata: dict | None = None
    parent_context: str | None = None


# ----------------------------------------------------------------------
# 简历与岗位分析
# ----------------------------------------------------------------------


class ResumeAnalysis(Schema):
    """Resume Agent 输出。"""

    skills: list[str] = Field(default_factory=list)
    experiences: list[str] = Field(default_factory=list)
    projects: list[str] = Field(default_factory=list)
    education: list[str] = Field(default_factory=list)
    strengths: list[str] = Field(default_factory=list)


class SkillRequirementGroup(Schema):
    """保留岗位技能要求中的 AND/OR 关系及原文依据。"""

    mode: Literal["all", "any"]
    skills: list[str] = Field(min_length=1, max_length=20)
    source_quote: str = Field(min_length=1, max_length=600)


def normalize_role_title(value):
    """A missing title is a display fallback, never an invented role or a requirement."""
    if value is None or (isinstance(value, str) and value.strip().casefold() in
                         {"", "未提供岗位名称", "未提供", "未指定岗位", "未知", "none", "null", "n/a"}):
        return "目标岗位"
    return value


class JobAnalysis(Schema):
    """JD Agent 输出。"""

    job_title: str = "目标岗位"
    _normalize_title = field_validator("job_title", mode="before")(normalize_role_title)
    required_skills: list[str] = Field(default_factory=list, description="逐项必须满足的技能，不展开任选技能组")
    skill_requirements: list[SkillRequirementGroup] = Field(
        default_factory=list,
        description="技能要求分组；any 表示至少一项，all 表示全部满足，保留原文 source_quote",
    )
    preferred_skills: list[str] = Field(default_factory=list)
    responsibilities: list[str] = Field(default_factory=list)
    experience_requirement: str | None = None
    education_requirement: str | None = None

    @model_validator(mode="after")
    def validate_requirement_groups(self, info: ValidationInfo) -> JobAnalysis:
        # Enforce only on fresh extraction; historical reports remain readable.
        if not (info.context or {}).get("strict_requirement_groups"):
            return self
        required = {" ".join(skill.split()).casefold() for skill in self.required_skills}
        conflicts = {
            skill for group in self.skill_requirements if group.mode == "any" and len(group.skills) > 1
            for skill in group.skills if " ".join(skill.split()).casefold() in required
        }
        if conflicts:
            names = "、".join(sorted(conflicts)[:5])
            raise ValueError(
                f"任选组成员被重复列为逐项必需：{names}。按JD原文修正；仅任选时移除重复必需项，"
                "若原文另有独立强制要求则保留该必需项，并移除已被满足的冗余任选组。"
            )
        return self


# ----------------------------------------------------------------------
# 岗位匹配
# ----------------------------------------------------------------------


class MatchScores(Schema):
    """岗位匹配分项分数，范围为 0～100。"""

    skill: float = Field(ge=0, le=100)
    experience: float = Field(ge=0, le=100)
    responsibility: float = Field(ge=0, le=100)
    education: float = Field(ge=0, le=100)
    bonus: float = Field(ge=0, le=100)


class MatchEvaluation(Schema):
    """
    Match Agent 输出。

    Agent 只生成分项分数和分析内容，
    total_score 由 Python 根据固定权重计算。
    """

    scores: MatchScores
    matched_skills: list[str] = Field(default_factory=list)
    missing_skills: list[str] = Field(default_factory=list)
    strengths: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)


class VerificationIssue(Schema):
    """最终确认的问题；不承载模型的思考过程。"""

    kind: Literal["unsupported_claim", "proficiency_overstatement", "requirement_logic", "hard_requirement", "temporal_reasoning"]
    field: str = Field(default="", max_length=80, description="可省略；提供claim_id时由程序确定字段。")
    claim_id: str | None = Field(
        default=None,
        pattern=r"^(?:(?:matched_skills|missing_skills|strengths|risks|suggestions):[1-9]\d{0,4}|scores:(?:skill|experience|responsibility|education|bonus))$",
        description="选择本轮报告条目的真实id，原句由程序回填。",
    )
    claim: str = Field(default="", max_length=160)
    source: Literal["resume", "jd"] = Field(default="resume", description="提供evidence_id时由程序确定来源。")
    evidence_id: str | None = Field(
        default=None, pattern=r"^(resume|jd):[1-9]\d{0,4}$",
        description="选取输入原文片段的id，由程序回填原文；不得编造编号。",
    )
    evidence: str = Field(default="", max_length=240, description="逐字引用原文；原文完全缺乏依据时可为空")
    problem: str = Field(min_length=1, max_length=160)
    suggested_fix: str = Field(min_length=1, max_length=160)

    @model_validator(mode="after")
    def require_claim_reference(self) -> VerificationIssue:
        if not self.claim_id and not self.claim:
            raise ValueError("需选择报告条目claim_id，或提供可核对的报告原句")
        if not self.claim_id and not self.field:
            raise ValueError("旧版原句引用需要提供对应字段")
        return self


class VerificationFailureDetail(Schema):
    field: str = Field(max_length=160)
    code: str = Field(max_length=80)


class VerificationAttemptFailure(Schema):
    round: int = Field(ge=1, le=4)
    code: str = Field(max_length=80)
    details: list[VerificationFailureDetail] = Field(default_factory=list, max_length=8)


class VerificationSummary(Schema):
    status: Literal["passed", "needs_review", "correction_unverified", "timeout", "service_error", "manual_accepted"]
    summary: str = Field(max_length=240)
    issues: list[VerificationIssue] = Field(default_factory=list, max_length=3)
    corrections: list[str] = Field(default_factory=list, max_length=6)
    rounds: int = Field(ge=0)
    correction_applied: bool = False
    failure_code: Literal[
        "invalid_json", "invalid_schema", "invalid_evidence", "output_truncated", "empty_output",
        "timeout", "model_service_error", "budget_exceeded", "insufficient_credits",
    ] | None = None
    failure_details: list[VerificationFailureDetail] = Field(default_factory=list, max_length=8)
    attempt_failures: list[VerificationAttemptFailure] = Field(default_factory=list, max_length=4)
    nonblocking: bool = False
    unresolved_issues: list[VerificationIssue] = Field(default_factory=list, max_length=3)


class MatchReport(Schema):
    """最终岗位匹配报告。"""

    assessment_date: date | None = None
    total_score: float = Field(ge=0, le=100)
    match_level: str
    scores: MatchScores

    matched_skills: list[str] = Field(default_factory=list)
    missing_skills: list[str] = Field(default_factory=list)
    strengths: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)

    resume_analysis: ResumeAnalysis
    job_analysis: JobAnalysis
    verification: VerificationSummary | None = None


class MatchRequest(Schema):
    """岗位匹配请求。"""

    resume_document_id: uuid.UUID
    task_brief: TaskBrief | None = None
    research_approved: bool = Field(default=False, description="是否授权检索公开岗位资料")
    jd_document_id: uuid.UUID | None = None
    jd_text: str | None = Field(
        default=None,
        max_length=settings.MAX_DOCUMENT_TEXT_CHARS,
    )

    @model_validator(mode="after")
    def validate_jd_source(self) -> MatchRequest:
        if self.jd_document_id is None and not self.jd_text:
            raise ValueError("jd_document_id 和 jd_text 至少提供一项")

        return self


# ----------------------------------------------------------------------
# 面试计划
# ----------------------------------------------------------------------


class InterviewQuestion(Schema):
    question: str
    question_type: str
    purpose: str
    answer_points: list[str] = Field(
        min_length=3, max_length=5,
        description="3—5 条具体、非空的参考回答要点，不得使用冒号等标点或占位文字代替内容",
    )

    @field_validator("answer_points")
    @classmethod
    def require_answer_content(cls, points: list[str]) -> list[str]:
        cleaned = [point.strip() for point in points]
        placeholders = {"待补充", "待完善", "暂无", "略", "无", "na", "none", "null"}
        content = ["".join(char for char in point.casefold() if char.isalnum()) for point in cleaned]
        if any(not value or value in placeholders for value in content):
            raise ValueError("回答要点必须包含实际内容，不能只填标点或占位文字")
        if len({point.casefold() for point in cleaned}) != len(cleaned):
            raise ValueError("同一题的回答要点不能重复")
        return cleaned


class InterviewPlan(Schema):
    job_title: str = "目标岗位"
    _normalize_title = field_validator("job_title", mode="before")(normalize_role_title)
    focus_areas: list[str] = Field(default_factory=list)
    questions: list[InterviewQuestion] = Field(default_factory=list)


class InterviewRequest(Schema):
    """根据岗位匹配任务生成面试计划。"""

    match_run_id: uuid.UUID
    task_brief: TaskBrief | None = None
    difficulty: Literal[
        "junior",
        "intermediate",
        "senior",
    ] = "intermediate"
    question_count: int = Field(default=8, ge=3, le=15)


# ----------------------------------------------------------------------
# 学习计划
# ----------------------------------------------------------------------


class LearningItem(Schema):
    skill: str
    priority: Literal["high", "medium", "low"]
    reason: str
    estimated_days: int = Field(ge=1, le=365)
    tasks: list[str] = Field(default_factory=list)


class LearningPlan(Schema):
    target_role: str = "目标岗位"
    _normalize_title = field_validator("target_role", mode="before")(normalize_role_title)
    summary: str
    items: list[LearningItem] = Field(default_factory=list)
    weekly_plan: list[str] = Field(default_factory=list)


class LearningRequest(Schema):
    """根据岗位匹配任务生成学习计划。"""

    match_run_id: uuid.UUID
    task_brief: TaskBrief | None = None
    available_weeks: int = Field(default=4, ge=1, le=24)
    hours_per_week: int = Field(default=10, ge=1, le=80)


# ----------------------------------------------------------------------
# 结果校验与自我纠错 ⭐ 新增
# ----------------------------------------------------------------------


class MatchEvaluationPatch(Schema):
    """Only changed fields; scores, when changed, still use the complete five dimensions."""

    scores: MatchScores | None = None
    matched_skills: list[str] | None = None
    missing_skills: list[str] | None = None
    strengths: list[str] | None = None
    risks: list[str] | None = None
    suggestions: list[str] | None = None

    @model_validator(mode="after")
    def require_change(self) -> MatchEvaluationPatch:
        if not self.model_dump(exclude_none=True):
            raise ValueError("修正字段不能为空；删除全部风险时使用 risks=[]")
        return self


class VerificationResult(Schema):
    """Self-Correction 验证节点输出。"""

    is_faithful: bool = Field(
        description="生成的内容（如匹配报告、分析等）是否完全基于提供的文档事实（如简历、JD等）？是否存在毫无依据的编造（幻觉）？"
    )
    reason: str = Field(
        min_length=1,
        max_length=120,
        description="只给最终结论，最多120字；不输出推理过程、自问自答或已撤回的疑点",
    )
    issues: list[VerificationIssue] = Field(default_factory=list, max_length=3)
    corrected_fields: MatchEvaluationPatch | None = Field(
        default=None, description="仅返回需要替换的字段，列表提供修正后的完整列表；删除全部风险用 risks=[]。",
    )
    corrected_evaluation: MatchEvaluation | None = Field(
        default=None,
        description="兼容旧版完整修正输出；优先使用 corrected_fields，此字段保持 null，二者不得同时填写。",
    )

    @model_validator(mode="after")
    def validate_verdict(self) -> VerificationResult:
        if self.corrected_fields is not None and self.corrected_evaluation is not None:
            raise ValueError("只使用一种修正方式")
        if self.is_faithful and (self.issues or self.corrected_evaluation is not None or self.corrected_fields is not None):
            raise ValueError("校验通过时不得同时返回问题或修正版")
        if not self.is_faithful and not self.issues:
            raise ValueError("校验未通过时必须提供具体问题")
        return self


# ----------------------------------------------------------------------
# Agent 任务
# ----------------------------------------------------------------------


class RunResponse(Schema):
    run_id: uuid.UUID
    task_type: str
    status: str
    display_title: str | None = None
    summary_score: float | None = None
    result: dict | None = None
    error_message: str | None = None
    input_data: dict | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


# ----------------------------------------------------------------------
# 共享知识库 LLM Wiki
# ----------------------------------------------------------------------


class PublicWikiSourceRef(Schema):
    document_id: uuid.UUID
    filename: str
    status: str = "ready"
    processing_stage: str = "completed"
    chunk_count: int = 0
    quote_count: int = 0
    sample_quotes: list[str] = Field(default_factory=list)


class PublicWikiPageRef(Schema):
    slug: str
    title: str
    category: str = "综合综述"


class PublicWikiPageSummary(Schema):
    slug: str
    title: str
    category: str
    summary: str
    links: list[str] = Field(default_factory=list)
    source_count: int = 0
    degree: int = 0
    contradiction_count: int = 0
    version: int = 1
    updated_at: datetime | None = None


class PublicWikiPageDetail(PublicWikiPageSummary):
    content_md: str
    source_doc_ids: list[str] = Field(default_factory=list)
    sources: list[PublicWikiSourceRef] = Field(default_factory=list)
    related_pages: list[PublicWikiPageRef] = Field(default_factory=list)
    backlinks: list[PublicWikiPageRef] = Field(default_factory=list)
    contradictions: list[str] = Field(default_factory=list)
    created_at: datetime | None = None


class PublicWikiGraphNode(Schema):
    slug: str
    title: str
    category: str
    summary: str = ""
    source_count: int = 0
    degree: int = 0
    in_degree: int = 0
    out_degree: int = 0


class PublicWikiGraphEdge(Schema):
    source: str
    target: str


class PublicWikiGraph(Schema):
    nodes: list[PublicWikiGraphNode] = Field(default_factory=list)
    edges: list[PublicWikiGraphEdge] = Field(default_factory=list)
    focus_slug: str | None = None
    total_nodes: int = 0
    total_edges: int = 0
    truncated: bool = False


class PublicWikiStats(Schema):
    total_pages: int = 0
    public_docs_total: int = 0
    compiled_docs: int = 0
    pending_docs: int = 0
    failed_docs: int = 0
    orphan_pages: int = 0
    unreferenced_pages: int = 0
    broken_links: int = 0
    contradictions_count: int = 0


class PublicWikiCompileJobStatus(Schema):
    running: bool = False
    stop_requested: bool = False
    waiting_for_current: bool = False
    active: int = 0
    total: int = 0
    processed: int = 0
    compiled: int = 0
    failed: int = 0
    last_error: str = ""


class PublicWikiIndexResponse(Schema):
    pages: list[PublicWikiPageSummary] = Field(default_factory=list)
    categories: list[str] = Field(default_factory=list)
    category_counts: dict[str, int] = Field(default_factory=dict)
    total: int = 0
    page: int = 1
    page_size: int | None = None
    has_more: bool = False
    stats: PublicWikiStats = Field(default_factory=PublicWikiStats)
    graph: PublicWikiGraph = Field(default_factory=PublicWikiGraph)
    compile_job: PublicWikiCompileJobStatus = Field(default_factory=PublicWikiCompileJobStatus)


class PublicWikiLogItem(Schema):
    id: uuid.UUID
    action: str
    summary: str
    affected_slugs: list[str] = Field(default_factory=list)
    details: dict = Field(default_factory=dict)
    created_at: datetime | None = None


class PublicWikiIngestionItem(Schema):
    document_id: uuid.UUID
    filename: str
    status: str
    attempts: int = 0
    affected_slugs: list[str] = Field(default_factory=list)
    error_message: str | None = None
    compiled_at: datetime | None = None
    updated_at: datetime | None = None


class PublicWikiLogsResponse(Schema):
    logs: list[PublicWikiLogItem] = Field(default_factory=list)
    ingestions: list[PublicWikiIngestionItem] = Field(default_factory=list)
    total_logs: int = 0
    has_more_logs: bool = False
    total_ingestions: int = 0
    has_more_ingestions: bool = False
    ingestion_counts: dict[str, int] = Field(default_factory=dict)


class PublicWikiCompileRequest(Schema):
    limit: int = Field(default=3, ge=1, le=20)
    document_ids: list[uuid.UUID] | None = Field(default=None, max_length=20)
    force: bool = False


class PublicWikiCompileResponse(Schema):
    processed: int = 0
    compiled_doc_ids: list[str] = Field(default_factory=list)
    failed_doc_ids: list[str] = Field(default_factory=list)
    affected_slugs: list[str] = Field(default_factory=list)
    pending_docs: int = 0


class PublicWikiCompileAllRequest(Schema):
    include_failed: bool = True
    force: bool = False
    failed_only: bool = False


class PublicWikiCompileAllResponse(Schema):
    started: bool = False
    job: PublicWikiCompileJobStatus = Field(default_factory=PublicWikiCompileJobStatus)


class PublicWikiLintRequest(Schema):
    use_llm: bool = True


class PublicWikiLintResponse(Schema):
    stale_sources_cleaned: int = 0
    broken_links: dict[str, list[str]] = Field(default_factory=dict)
    duplicate_titles: dict[str, list[str]] = Field(default_factory=dict)
    missing_paragraph_evidence: list[str] = Field(default_factory=list)
    orphan_pages: list[str] = Field(default_factory=list)
    unreferenced_pages: list[str] = Field(default_factory=list)
    uncompiled_doc_ids: list[str] = Field(default_factory=list)
    contradictions: dict[str, list[str]] = Field(default_factory=dict)
    semantic_suggestions: dict[str, list[str]] = Field(default_factory=dict)
    semantic_notes: list[str] = Field(default_factory=list)
    semantic_batches_total: int = 0
    semantic_batches_failed: int = 0
    llm_checked: bool = False
    summary: str = ""


class PublicWikiUpdateRequest(Schema):
    title: str = Field(min_length=1, max_length=200)
    category: str = Field(min_length=1, max_length=80)
    summary: str = Field(default="", max_length=600)
    content_md: str = Field(min_length=1, max_length=100000)
    contradictions: list[str] | None = Field(default=None, max_length=20)
    expected_version: int | None = Field(default=None, ge=1)


class PublicWikiRepairRequest(Schema):
    merge_duplicates: bool = True
    merges: dict[str, list[str]] | None = None
    link_targets: dict[str, str] = Field(default_factory=dict, max_length=200)


class PublicWikiRepairResponse(Schema):
    merges: list[dict] = Field(default_factory=list)
    repaired_links: int = 0
    unwrapped_links: int = 0
    restored_evidence: list[str] = Field(default_factory=list)
