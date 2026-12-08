"""
项目数据库模型。

核心表：
- users / user_voice_preferences / auth_sessions: 账号与会话认证
- documents / document_parses / document_search_indexes / document_jobs / document_deletions: 文档解析与索引流水线
- agent_runs / mobile_jobs / task_checkpoints / task_steps / career_preparations: 后台任务编排与恢复
- task_workspaces / workspace_files / chat_artifacts: 任务工作区与对话生成产物
- conversations / messages / chat_generation_leases: 智能对话与生成互斥
- credit_wallets / credit_entries / rate_limit_buckets / operation_leases: 积分账本与配额限流
- tool_sessions / tool_attempts / execution_spans / mock_interview_sessions / local_inference_*: 工具审计、链路追踪、模拟面试与本地推理调度
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class User(Base):
    """系统用户账号模型。"""

    __tablename__ = "users"
    __table_args__ = {"comment": "系统用户账号表"}
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, comment="用户主键 ID")
    username: Mapped[str] = mapped_column(String(32), unique=True, nullable=False, comment="唯一登录用户名（小写）")
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False, comment="密码哈希值")
    is_admin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, comment="是否为管理员账号")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, comment="账号是否启用")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), comment="注册时间")
    voice_preference: Mapped[UserVoicePreference | None] = relationship(
        lazy="selectin", uselist=False, cascade="all, delete-orphan", passive_deletes=True,
    )


class UserVoicePreference(Base):
    """Per-user interviewer voice. The value is re-validated against the active
    provider's whitelist on read, so switching TTS_PROVIDER cannot leak an id
    from the other provider's catalogue into synthesis."""

    __tablename__ = "user_voice_preferences"
    __table_args__ = {"comment": "用户语音播报音色偏好表"}
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True, comment="所属用户 ID",
    )
    voice: Mapped[str] = mapped_column(String(32), nullable=False, comment="用户选定的 TTS 音色标识")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), comment="偏好更新时间",
    )


class AuthSession(Base):
    __tablename__ = "auth_sessions"
    __table_args__ = {"comment": "用户登录会话令牌表"}
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True, comment="访问令牌 SHA-256 哈希值")
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"),
                                               index=True, comment="所属用户 ID")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True, comment="令牌过期时间")


class CreditWallet(Base):
    """Integer milli-points; the database, never the browser, owns the balance."""
    __tablename__ = "credit_wallets"
    __table_args__ = (
        CheckConstraint("balance_units >= 0", name="credit_balance_nonnegative"),
        CheckConstraint("reserved_units >= 0 AND reserved_units <= balance_units", name="credit_reserve_valid"),
        {"comment": "用户积分钱包表（1 积分 = 1000 毫分单位）"},
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True, comment="所属用户 ID",
    )
    balance_units: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, comment="总积分余额（毫分单位）")
    reserved_units: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, comment="进行中任务预留积分（毫分单位）")
    last_checkin_date: Mapped[date | None] = mapped_column(Date, comment="最近签到日期（北京时间）")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), comment="钱包创建时间")


class CreditEntry(Base):
    """One durable receipt per award/model attempt, including an expiring reservation."""
    __tablename__ = "credit_entries"
    __table_args__ = {"comment": "用户积分变动与模型用量结算流水表"}
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, comment="流水记录主键 ID")
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True, comment="所属用户 ID",
    )
    idempotency_key: Mapped[str] = mapped_column(String(180), unique=True, nullable=False, comment="防重复记账幂等键")
    kind: Mapped[str] = mapped_column(String(24), nullable=False, comment="流水类型：initial/checkin/usage/admin_grant")
    status: Mapped[str] = mapped_column(String(16), nullable=False, comment="结算状态：pending/settled/released")
    delta_units: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, comment="实际变动积分（正数增加，负数扣减，毫分单位）")
    reserved_units: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, comment="当前预留冻结积分（毫分单位）")
    model: Mapped[str | None] = mapped_column(String(160), comment="触发计费的模型名称")
    operation: Mapped[str | None] = mapped_column(String(160), comment="触发计费的业务操作标识或接口路径")
    execution_id: Mapped[str | None] = mapped_column(String(80), index=True, comment="关联执行链路或任务 ID")
    span_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), comment="关联调用跨度 Span ID")
    input_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, comment="输入 Token 数量")
    output_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, comment="输出 Token 数量")
    usage_source: Mapped[str | None] = mapped_column(String(24), comment="用量来源：provider（服务商返回）/estimated（估算）")
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), comment="管理员发放时的操作人 ID",
    )
    note: Mapped[str | None] = mapped_column(Text, comment="人工备注或结算说明")
    units_per_token: Mapped[int] = mapped_column(Integer, nullable=False, default=1, comment="记账时每 Token 折算毫分倍率")
    balance_after_units: Mapped[int | None] = mapped_column(BigInteger, comment="结算后钱包总余额（毫分单位）")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True, comment="预留冻结过期回收时间")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True, comment="记录创建时间")
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), comment="结算或释放完成时间")


class RateLimitBucket(Base):
    __tablename__ = "rate_limit_buckets"
    __table_args__ = {"comment": "接口调用频次与每日生成限流计数桶表"}
    key: Mapped[str] = mapped_column(String(160), primary_key=True, comment="限流维度键（按 IP、用户或全局窗口）")
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True, comment="统计时间窗口起点")
    count: Mapped[int] = mapped_column(Integer, nullable=False, comment="当前窗口内已消耗次数")


class OperationLease(Base):
    __tablename__ = "operation_leases"
    __table_args__ = {"comment": "单用户长耗时操作并发控制租约表"}
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, comment="租约主键 ID")
    owner_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"),
                                                index=True, comment="所属用户 ID")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True, comment="租约自动过期时间")


class ChatGenerationLease(Base):
    __tablename__ = "chat_generation_leases"
    __table_args__ = {"comment": "单个对话会话的流式生成互斥锁表"}
    conversation_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True),
        ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True, comment="关联对话会话 ID")
    token: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, comment="当前生成任务的租约令牌")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True, comment="生成锁自动过期时间")


class MobileJob(Base):
    """Durable request identity and fenced execution; never stores credentials or input payloads."""
    __tablename__ = "mobile_jobs"
    __table_args__ = (
        CheckConstraint("status IN ('queued','running','completed','paused','failed','cancelled')",
                        name="mobile_job_status_valid"),
        Index("ix_mobile_jobs_status_created", "status", "created_at"),
        Index("ix_mobile_jobs_run_id", "run_id"),
        {"comment": "异步求职任务队列与租约调度表（岗位匹配、面试准备、学习计划等）"},
    )
    owner_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True, comment="任务所属用户 ID",
    )
    client_request_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, comment="客户端幂等请求 ID")
    request_signature: Mapped[str] = mapped_column(String(64), nullable=False, comment="请求参数 SHA-256 摘要（用于冲突检测）")
    kind: Mapped[str] = mapped_column(String(16), nullable=False, comment="任务种类：match/resume/interview/learning")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued", comment="队列状态：queued/running/completed/paused/failed/cancelled")
    run_id: Mapped[str | None] = mapped_column(String(64), comment="对应的 agent_runs.id")
    message: Mapped[str] = mapped_column(String(600), nullable=False, default="任务已提交", comment="面向前端展示的阶段进度文案")
    error: Mapped[str] = mapped_column(String(600), nullable=False, default="", comment="失败或中止原因说明")
    result: Mapped[dict | None] = mapped_column(JSONB, comment="任务输出摘要 JSON（含 run_id 与报告数据）")
    cancel_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, comment="是否已收到用户取消请求")
    # Server-validated task inputs, never authentication credentials. NULL marks legacy jobs.
    payload: Mapped[dict | None] = mapped_column(JSONB, comment="经服务端校验的脱敏任务输入参数")
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0", comment="累计调度执行次数")
    recovery_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0", comment="异常中断或校验失败后的恢复重试次数")
    model_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0", comment="本次执行已累计的大模型调用次数")
    retry_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false", comment="是否需要用户确认计费/配置变更后手动重试")
    failure_code: Mapped[str] = mapped_column(String(32), nullable=False, default="", server_default="", comment="结构化失败原因代码")
    lease_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), comment="当前执行 Worker 的租约令牌")
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True, comment="Worker 执行租约到期时间")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), comment="任务首次入队时间")
    queued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.clock_timestamp(), comment="最近一次进入待执行队列时间")


# ----------------------------------------------------------------------
# 文档和任务模型（原有 + Hash 校验更新）
# ----------------------------------------------------------------------


class Document(Base):
    """用户上传的简历、JD 或知识文档。"""

    __tablename__ = "documents"
    owner_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True, comment="文档所属用户 ID")
    visibility: Mapped[str] = mapped_column(String(16), nullable=False, default="private", server_default="private", index=True, comment="可见性：private（私有）/public（公开知识资料）")
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), comment="公开发布时间")
    publication_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false", comment="是否待索引完成后自动发布为公开资料")
    published_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), comment="执行公开发布的管理员 ID")
    __table_args__ = (
        CheckConstraint("visibility IN ('private', 'public')", name="ck_document_visibility"),
        CheckConstraint("visibility <> 'public' OR document_type = 'knowledge'", name="ck_public_knowledge_only"),
        {"comment": "用户文档及公共知识库资料主表"},
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        comment="文档主键 ID",
    )

    filename: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        comment="展示文件名",
    )

    document_type: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        index=True,
        comment="文档类型：resume（简历）/job_description（岗位）/knowledge（知识资料）",
    )

    minio_object_key: Mapped[str] = mapped_column(
        String(500),
        nullable=False,
        unique=True,
        comment="MinIO 对象存储路径键",
    )

    # ==========================================
    # ✨ Hash 字段：实现按所有者作用域的增量去重与秒传
    # ==========================================
    file_hash: Mapped[str | None] = mapped_column(
        String(64),
        index=True,
        nullable=True,
        comment="文件字节内容的 SHA-256 哈希值",
    )

    status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        index=True,
        comment="处理状态：processing（处理中）/ready（已就绪）/failed（失败）",
    )
    processing_stage: Mapped[str] = mapped_column(String(32), nullable=False, default="completed", server_default="completed", comment="细粒度处理阶段：queued/parsing/ocr/chunking/indexing/completed/failed")
    processing_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0", comment="解析或处理尝试次数")

    chunk_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        comment="切分生成的文本分块总数",
    )

    error_message: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="解析或处理失败原因说明",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="文档上传创建时间",
    )


class DocumentDeletion(Base):
    """Cleanup outbox survives removal of the document and its parse/index/job rows."""
    __tablename__ = "document_deletions"
    __table_args__ = (
        CheckConstraint("status IN ('pending','running','completed')", name="document_deletion_status_valid"),
        {"comment": "文档删除后的 MinIO 原文件与 Milvus 向量异步清理表"},
    )
    document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, comment="待清理的原文档 ID")
    owner_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), index=True, comment="原文档所属用户 ID",
    )
    object_key: Mapped[str] = mapped_column(String(1024), nullable=False, comment="待删除的 MinIO 对象键")
    bucket: Mapped[str] = mapped_column(String(255), nullable=False, comment="所属 MinIO 存储桶名称")
    vector_collection: Mapped[str | None] = mapped_column(String(255), comment="待清理的 Milvus 集合名称")
    vectors_deleted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, comment="Milvus 向量与 BM25 索引是否已清理")
    object_deleted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, comment="MinIO 原文件对象是否已清理")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", index=True, comment="清理状态：pending/running/completed")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="累计清理重试次数")
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True, comment="下次允许重试清理时间")
    lease_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), comment="清理任务租约令牌")
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True, comment="清理任务租约过期时间")
    error_code: Mapped[str | None] = mapped_column(String(80), comment="最近一次清理失败类型或错误码")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), comment="清理任务创建时间")
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), comment="清理完成时间")


class ToolSession(Base):
    """Server-bound execution allowance and resumable research plan."""
    __tablename__ = 'tool_sessions'
    __table_args__ = {"comment": "受控工具调用配额预算与研究计划会话表"}
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, comment="工具会话主键 ID")
    owner_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey('users.id', ondelete='CASCADE'), index=True, comment="所属用户 ID")
    scope_type: Mapped[str] = mapped_column(String(24), comment="业务作用域类型：chat/match/subagent")
    scope_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), index=True, comment="关联会话或任务 ID")
    web_authorized: Mapped[bool] = mapped_column(Boolean, default=False, comment="本次是否授权联网搜索公开信息")
    attempts: Mapped[int] = mapped_column(Integer, default=0, comment="当前累计工具调用次数")
    web_attempts: Mapped[int] = mapped_column(Integer, default=0, comment="当前累计联网搜索次数")
    max_attempts: Mapped[int] = mapped_column(Integer, comment="允许的最大工具调用总次数")
    max_web_attempts: Mapped[int] = mapped_column(Integer, comment="允许的最大联网搜索次数")
    deadline: Mapped[datetime] = mapped_column(DateTime(timezone=True), comment="工具执行截止时间")
    plan: Mapped[dict] = mapped_column(JSONB, default=dict, comment="可恢复研究计划步骤与来源清单 JSON")
    blocked_code: Mapped[str | None] = mapped_column(String(64), comment="熔断或配额阻断原因码")
    plan_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), comment="研究计划更新锁令牌")
    plan_lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), comment="研究计划锁过期时间")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), comment="会话更新时间")


class ToolAttempt(Base):
    """One receipt for every outbound attempt; no raw arguments or secrets."""
    __tablename__ = 'tool_attempts'
    __table_args__ = {"comment": "外部及知识库工具每次调用审计回执表"}
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, comment="调用记录主键 ID")
    session_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey('tool_sessions.id', ondelete='CASCADE'), index=True, comment="所属工具会话 ID")
    tool: Mapped[str] = mapped_column(String(80), comment="工具名称")
    provider: Mapped[str] = mapped_column(String(40), comment="实际执行提供方标识")
    args_hash: Mapped[str] = mapped_column(String(64), comment="调用参数 SHA-256 摘要（不记录原始敏感入参）")
    status: Mapped[str] = mapped_column(String(24), default='running', comment="调用状态：running/completed/failed/reused")
    error_code: Mapped[str | None] = mapped_column(String(64), comment="失败时的错误码")
    duration_ms: Mapped[int | None] = mapped_column(Integer, comment="工具执行耗时（毫秒）")
    result_count: Mapped[int | None] = mapped_column(Integer, comment="返回候选条数")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), comment="调用发起时间")


class DocumentJob(Base):
    """Transactional outbox and execution lease; broker messages contain only identity/version."""
    __tablename__ = "document_jobs"
    __table_args__ = {"comment": "文档异步解析与向量索引队列任务表"}
    document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True, comment="关联文档 ID")
    kind: Mapped[str] = mapped_column(String(16), primary_key=True, comment="作业类型：parse（解析）/index（索引）")
    generation: Mapped[int] = mapped_column(Integer, nullable=False, default=1, comment="任务代数版本号（防止旧消息覆盖新任务）")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", index=True, comment="状态：pending/published/running/completed/failed")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="累计执行次数")
    fingerprint: Mapped[str | None] = mapped_column(String(64), comment="切分或模型配置指纹摘要")
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), comment="下次允许调度重试时间")
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), comment="最近投递至消息队列时间")
    dispatch_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), comment="分发投递锁令牌")
    dispatch_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), comment="分发投递锁过期时间")
    lease_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), comment="Worker 消费执行租约令牌")
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True, comment="Worker 消费租约过期时间")


class DocumentParse(Base):
    """Versioned parsing sidecar, compatible with existing document/index schemas."""
    __tablename__ = "document_parses"
    __table_args__ = {"comment": "文档解析文本、版面结构与父子分块数据表"}
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True, comment="关联文档 ID",
    )
    pipeline_version: Mapped[str] = mapped_column(String(64), nullable=False, comment="文档解析流水线版本号")
    text: Mapped[str] = mapped_column(Text, nullable=False, comment="提取后的完整纯文本")
    blocks: Mapped[list] = mapped_column(JSONB, nullable=False, comment="版面结构块列表（含页码、章节、坐标与正文）")
    chunks: Mapped[list] = mapped_column(JSONB, nullable=False, comment="用于检索的子分块内容及元数据列表")
    parents: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]", comment="用于上下文回溯的父段落列表")
    chunking_config: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}", comment="切分参数及指纹配置 JSON")


class DocumentSearchIndex(Base):
    """Durable index queue. Uncommitted/failed vectors are never eligible for retrieval."""
    __tablename__ = "document_search_indexes"
    __table_args__ = {"comment": "文档 Milvus 向量与 BM25 索引构建状态表"}
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True, comment="关联文档 ID",
    )
    signature: Mapped[str] = mapped_column(String(64), nullable=False, comment="当前索引所对应的 Embedding 与集合签名")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", comment="索引状态：pending/ready/failed")
    error_message: Mapped[str | None] = mapped_column(Text, comment="索引构建失败原因说明")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), comment="索引状态更新时间")


class AgentRun(Base):
    """Agent 任务执行记录。"""

    __tablename__ = "agent_runs"
    __table_args__ = {"comment": "Agent 求职分析任务执行记录表（匹配报告、面试题、学习计划）"}
    owner_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True, comment="任务所属用户 ID")

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        comment="任务运行主键 ID（同时作为 LangGraph thread_id）",
    )

    task_type: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        index=True,
        comment="任务类型：match（岗位匹配）/interview（面试准备）/learning_plan（学习计划）",
    )

    status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        index=True,
        comment="执行状态：running/paused/completed/failed",
    )

    input_data: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        comment="任务输入参数与人工审核标记 JSON",
    )

    result_data: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        comment="任务最终输出结果 JSON（匹配报告/面试计划/学习计划）",
    )

    error_message: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="任务异常失败错误信息",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="任务创建时间",
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        comment="任务最近更新时间",
    )


class TaskCheckpoint(Base):
    """Owned task memory and immutable initial input, independent of chat summaries."""
    __tablename__ = "task_checkpoints"
    __table_args__ = {"comment": "后台异步任务状态快照与跨节点结构化记忆表"}
    run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("agent_runs.id", ondelete="CASCADE"), primary_key=True, comment="关联任务 ID")
    owner_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True, comment="所属用户 ID")
    initial_state: Mapped[dict] = mapped_column(JSONB, nullable=False, comment="任务初始状态快照（不可变输入）")
    state: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, comment="当前最新工作流状态 JSON")
    memory: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, comment="跨节点步骤记忆（目标、已完成步、决策记录、交付校验）")
    manifest: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}", comment="任务运行版本、模型配置指纹与采纳记录 JSON")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, comment="检查点递增版本号")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), comment="检查点更新时间")


class TaskStep(Base):
    """Fenced node receipt. Completed outputs are reused; uncertain paid work requires consent."""
    __tablename__ = "task_steps"
    __table_args__ = {"comment": "后台任务工作流节点幂等执行回执表"}
    run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("agent_runs.id", ondelete="CASCADE"), primary_key=True, comment="关联任务 ID")
    node: Mapped[str] = mapped_column(String(80), primary_key=True, comment="工作流节点名称")
    input_hash: Mapped[str] = mapped_column(String(64), primary_key=True, comment="节点输入参数的 SHA-256 哈希")
    status: Mapped[str] = mapped_column(String(16), nullable=False, comment="节点状态：running/completed")
    result: Mapped[dict | None] = mapped_column(JSONB, comment="节点输出状态补丁 JSON")
    job_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, comment="发起该节点执行的 mobile_jobs 请求 ID")
    lease_token: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, comment="执行该节点时持有的 Worker 租约令牌")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), comment="节点状态更新时间")


class TaskWorkspace(Base):
    """Durable, replaceable export request; isolated from paid task execution."""
    __tablename__ = 'task_workspaces'
    __table_args__ = {"comment": "任务结果衍生工作区文件生成状态表"}
    run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey('agent_runs.id', ondelete='CASCADE'), primary_key=True, comment="关联任务 ID")
    owner_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey('users.id', ondelete='CASCADE'), index=True, comment="所属用户 ID")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default='queued', comment="导出状态：queued/running/ready/failed")
    bundle: Mapped[str] = mapped_column(String(16), nullable=False, default='core', server_default='core', comment="产物套件规格：core（核心文档包）/full（全套）")
    generation: Mapped[int] = mapped_column(Integer, nullable=False, default=1, comment="工作区构建代数")
    source_hash: Mapped[str] = mapped_column(String(64), nullable=False, comment="上游任务结果内容哈希摘要")
    ready_generation: Mapped[int | None] = mapped_column(Integer, comment="当前已对外可读的就绪版本号")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="累计渲染尝试次数")
    lease_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), comment="工作区渲染租约令牌")
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), comment="工作区渲染租约到期时间")
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), comment="下次允许重试生成时间")
    error: Mapped[str | None] = mapped_column(String(40), comment="渲染失败错误码")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), comment="工作区状态更新时间")


class WorkspaceFile(Base):
    """Small text artifacts only; paths are logical names, never host paths."""
    __tablename__ = 'workspace_files'
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, comment="工作区文件主键 ID")
    run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey('task_workspaces.run_id', ondelete='CASCADE'), index=True, comment="所属工作区任务 ID")
    generation: Mapped[int] = mapped_column(Integer, nullable=False, comment="所属构建版本号")
    path: Mapped[str] = mapped_column(String(100), nullable=False, comment="逻辑相对路径文件名")
    media_type: Mapped[str] = mapped_column(String(80), nullable=False, comment="文件 MIME 媒体类型")
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, comment="文件内容 SHA-256 哈希")
    size: Mapped[int] = mapped_column(Integer, nullable=False, comment="文件字节大小")
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, comment="产物文件二进制内容")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), comment="文件生成时间")
    __table_args__ = (
        Index('uq_workspace_file_path', 'run_id', 'path', unique=True),
        {"comment": "任务工作区生成的衍生文档文件表"},
    )


class ChatArtifact(Base):
    """Owner- and conversation-scoped verified DOCX/PDF/MD deliverables generated in sandbox."""
    __tablename__ = 'chat_artifacts'
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, comment="对话交付产物主键 ID")
    owner_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey('users.id', ondelete='CASCADE'), index=True, nullable=False, comment="所属用户 ID")
    conversation_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey('conversations.id', ondelete='CASCADE'), index=True, nullable=False, comment="所属对话会话 ID")
    scope_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), index=True, nullable=False, comment="单轮生成或技能调用作用域 ID")
    title: Mapped[str] = mapped_column(String(160), nullable=False, comment="交付文件展示标题")
    path: Mapped[str] = mapped_column(String(100), nullable=False, comment="沙箱输出逻辑文件名")
    media_type: Mapped[str] = mapped_column(String(100), nullable=False, comment="文件 MIME 媒体类型")
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, comment="文件内容 SHA-256 哈希")
    size: Mapped[int] = mapped_column(Integer, nullable=False, comment="文件字节大小")
    verification: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default='{}', comment="交付产物格式与结构校验结果 JSON")
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, comment="交付文件二进制内容（DOCX/PDF/MD）")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), comment="产物保存时间")
    __table_args__ = (
        Index('uq_chat_artifact_scope_path', 'conversation_id', 'scope_id', 'path', unique=True),
        {"comment": "智能对话沙箱生成的简历/报告等交付文档表"},
    )


class LocalInferenceLease(Base):
    """Cross-process admission for memory-bound native inference, separate from user quotas."""
    __tablename__ = "local_inference_leases"
    __table_args__ = {"comment": "本地模型（ASR/TTS/OCR/Rerank）跨进程推理互斥租约表"}
    resource: Mapped[str] = mapped_column(String(32), primary_key=True, comment="受控本地推理资源名称")
    token: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, comment="当前占用资源的租约令牌")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, comment="租约自动过期时间")


class LocalInferenceWaiter(Base):
    """Bounded FIFO for the project's local models, shared by API and workers."""
    __tablename__ = "local_inference_waiters"
    __table_args__ = {"comment": "本地推理资源跨进程排队等待队列表"}
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, comment="排队等待票据主键 ID")
    kind: Mapped[str] = mapped_column(String(16), nullable=False, comment="请求的本地推理任务类型：asr/tts/ocr/rerank")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), comment="入队时间")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True, comment="排队过期清理时间")


class MockInterviewSession(Base):
    """An owned practice session; questions/answers survive refresh and server restart."""
    __tablename__ = "mock_interview_sessions"
    __table_args__ = {"comment": "交互式模拟面试会话与问答回合表"}
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, comment="模拟面试会话主键 ID")
    owner_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True, comment="所属用户 ID")
    source_plan_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_runs.id", ondelete="SET NULL"), comment="关联的面试准备计划任务 ID")
    title: Mapped[str] = mapped_column(String(200), nullable=False, comment="模拟面试会话标题")
    questions: Mapped[list] = mapped_column(JSONB, nullable=False, comment="面试题目及考察要点列表 JSON")
    turns: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, comment="用户作答与 AI 追问点评回合记录 JSON")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active", comment="会话状态：active（进行中）/finished（已结束）")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="乐观并发控制版本号")
    lease_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), comment="当前作答生成回合锁令牌")
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), comment="生成回合锁到期时间")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), comment="会话创建时间")
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), comment="面试完成总结时间")


# ----------------------------------------------------------------------
# 对话历史模型
# ----------------------------------------------------------------------


class Conversation(Base):
    """对话会话。"""

    __tablename__ = "conversations"
    __table_args__ = {"comment": "智能对话会话主表"}
    owner_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True, comment="会话所属用户 ID")

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        comment="会话主键 ID",
    )

    user_id: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
        index=True,
        comment="兼容历史外部用户标识（可选）",
    )

    title: Mapped[str] = mapped_column(
        String(200),
        nullable=False,
        default="新对话",
        comment="对话标题（自动生成或用户手动重命名）",
    )

    pinned: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
        comment="是否置顶显示",
    )

    model: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        default="qwen-plus",
        comment="会话默认使用的大模型名称",
    )

    message_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        comment="会话累计消息条数",
    )

    task_brief: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}", comment="对话关联求职目标与任务简报 JSON")

    context_summary: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="由摘要模型生成的历史上下文压缩摘要",
    )

    summary_until_message_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
        comment="摘要已覆盖到的最后一条消息 ID",
    )

    summary_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
        comment="摘要递增版本号",
    )

    meta_data: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        comment="会话级扩展元数据 JSON",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="会话创建时间",
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        comment="会话最近更新或活跃时间",
    )

    # 🌟 修复点：添加 lazy="raise" 防范异步延迟加载崩溃
    messages: Mapped[list[Message]] = relationship(
        back_populates="conversation",
        passive_deletes=True,
        cascade="all, delete-orphan",
        order_by="Message.created_at",
        lazy="raise",
    )


class Message(Base):
    """对话消息。"""

    __tablename__ = "messages"
    __table_args__ = {"comment": "智能对话消息明细表"}

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        comment="消息主键 ID",
    )

    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="所属对话会话 ID",
    )

    role: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        comment="消息角色：user（用户）/assistant（助手）/system（系统）",
    )

    content: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="消息正文内容",
    )

    tokens: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        comment="消息估算或结算 Token 数量",
    )

    meta_data: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        comment="消息元数据（含引用来源、工具调用轨迹、子代理与耗时统计）",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="消息创建时间",
    )

    # 🌟 修复点：添加 lazy="selectin" 防范异步延迟加载崩溃
    conversation: Mapped[Conversation] = relationship(
        back_populates="messages",
        lazy="selectin",
    )


class SkillDraft(Base):
    """A generated skill reply before any acceptance changes."""

    __tablename__ = "skill_drafts"
    __table_args__ = {"comment": "技能交付验收前的初稿快照"}

    message_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("messages.id", ondelete="CASCADE"), primary_key=True,
    )
    content: Mapped[str] = mapped_column(Text, nullable=False)
    finish_reason: Mapped[str] = mapped_column(String(40), nullable=False)


class ExecutionSpan(Base):
    """Metadata-only causal spans; no prompts, tool arguments, audio or credentials."""
    __tablename__ = 'execution_spans'
    __table_args__ = (
        Index('ix_execution_spans_owner_execution', 'owner_id', 'execution_id', 'started_at'),
        {"comment": "全链路阶段耗时与因果追踪 Span 表（不含提示词及敏感入参）"},
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, comment="Span 主键 ID")
    owner_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey('users.id', ondelete='CASCADE'), comment="所属用户 ID")
    execution_id: Mapped[str] = mapped_column(String(80), nullable=False, comment="所属请求或任务执行标识")
    parent_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), comment="父级 Span ID")
    name: Mapped[str] = mapped_column(String(100), nullable=False, comment="阶段或操作名称")
    kind: Mapped[str] = mapped_column(String(24), nullable=False, comment="跨度类型：turn/llm/retrieval/tool/worker")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default='running', comment="执行状态：running/completed/failed")
    model: Mapped[str | None] = mapped_column(String(160), comment="涉及的模型名称")
    cache_hit: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, comment="是否命中缓存")
    duration_ms: Mapped[int | None] = mapped_column(Integer, comment="执行耗时（毫秒）")
    error_code: Mapped[str | None] = mapped_column(String(80), comment="失败错误码")
    input_tokens: Mapped[int | None] = mapped_column(BigInteger, comment="输入 Token 数")
    output_tokens: Mapped[int | None] = mapped_column(BigInteger, comment="输出 Token 数")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), comment="开始时间")
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), comment="结束时间")


class CareerPreparation(Base):
    """Bounded parent plan. Children use existing durable workers and billing guards."""
    __tablename__ = 'career_preparations'
    __mapper_args__ = {'eager_defaults': True}
    __table_args__ = (
        Index('ix_preparations_owner_created', 'owner_id', 'created_at'),
        {"comment": "综合求职准备串联规划主表（统筹匹配、面试与学习阶段子任务）"},
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, comment="求职准备计划主键 ID")
    owner_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey('users.id', ondelete='CASCADE'), index=True, comment="所属用户 ID")
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False, comment="请求输入哈希（用于幂等去重）")
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, comment="综合求职准备输入配置 JSON")
    brief: Mapped[dict] = mapped_column(JSONB, nullable=False, comment="求职准备目标摘要 JSON")
    stages: Mapped[list] = mapped_column(JSONB, nullable=False, comment="各阶段子任务状态与关联 job_id 列表 JSON")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default='queued', comment="总计划状态：queued/running/paused/completed/failed")
    message: Mapped[str] = mapped_column(String(600), nullable=False, default='等待后台安排', comment="面向前端展示的总体进度提示")
    next_check_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True, comment="下次调度巡检推进时间")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), comment="计划创建时间")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), comment="计划更新时间")


class PublicWikiPage(Base):
    """管理员公开知识库自动编译沉淀的结构化 Wiki 词条层（raw 之上、log 旁路）。"""

    __tablename__ = "public_wiki_pages"
    __table_args__ = {"comment": "共享知识库自动编译生成的结构化 Markdown Wiki 词条表"}
    slug: Mapped[str] = mapped_column(String(128), primary_key=True, comment="Wiki 页面短链标识（kebab-case）")
    title: Mapped[str] = mapped_column(String(200), nullable=False, comment="Wiki 词条标题")
    category: Mapped[str] = mapped_column(String(80), nullable=False, default="综合综述", server_default="综合综述", index=True, comment="Wiki 分类目录")
    summary: Mapped[str] = mapped_column(String(600), nullable=False, default="", server_default="", comment="用于 index 目录与快速匹配的摘要")
    content_md: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="", comment="包含双链 [[slug]] 与来源引用的 Markdown 正文")
    links: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list, comment="出链目标 Wiki slug 列表 JSON")
    source_doc_ids: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list, comment="支撑该词条的公开原始文档 ID 列表 JSON")
    needs_rebuild: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    redirect_slug: Mapped[str | None] = mapped_column(String(128), comment="合并后指向主词条，原正文保留归档")
    paragraph_sources: Mapped[list[dict]] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    contradictions: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list, comment="不同原始资料间的冲突或待核查说明列表 JSON")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1", comment="词条编译修订版本号")
    compiled_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), comment="最近一次编译或修订的管理员 ID")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), comment="词条首次创建时间")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now(), comment="词条最近更新时间")


class PublicWikiIngestion(Base):
    """每份公开知识原始文档对应的 Wiki 增量编译状态与内容指纹。"""

    __tablename__ = "public_wiki_ingestions"
    __table_args__ = (
        CheckConstraint("status IN ('pending','processing','compiled','failed','unlinked')", name="ck_wiki_ingestion_status"),
        {"comment": "公共原始资料到 Wiki 的增量编译追踪表"},
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True, comment="关联的公开知识文档 ID",
    )
    source_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default="", comment="文档标题与解析文本的 SHA-256 指纹")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", server_default="pending", index=True, comment="编译状态：pending/processing/compiled/failed/unlinked")
    auto_queued: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0", comment="累计编译尝试次数")
    affected_slugs: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list, comment="本次编译创建或更新的 Wiki slug 列表 JSON")
    error_message: Mapped[str | None] = mapped_column(String(500), comment="编译失败时的摘要错误信息")
    compiled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), comment="最近一次成功编译时间")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now(), comment="入库记录更新时间")


class PublicWikiCompileControl(Base):
    """Shared compilation progress and leases, with a separate manual/automatic slot."""

    __tablename__ = "public_wiki_compile_control"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    batch: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    lease_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_document_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))


class PublicWikiLog(Base):
    """共享知识库 Wiki 的只追加变更日志（对应 Karpathy 架构 log.md）。"""

    __tablename__ = "public_wiki_logs"
    __table_args__ = {"comment": "共享知识库 Wiki 增量编译与巡检变更日志表"}
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, comment="Wiki 变更日志主键 ID")
    action: Mapped[str] = mapped_column(String(24), nullable=False, index=True, comment="操作类型：ingest/lint/manual/unlink")
    summary: Mapped[str] = mapped_column(String(500), nullable=False, comment="变更摘要说明")
    affected_slugs: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list, comment="受影响的 Wiki slug 列表 JSON")
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, comment="结构化变更与巡检明细 JSON")
    actor_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), comment="触发或执行操作的管理员 ID")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), index=True, comment="日志记录创建时间")
