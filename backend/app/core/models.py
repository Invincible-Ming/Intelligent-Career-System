"""
项目数据库模型。

核心表：
- documents: 上传文档
- agent_runs: Agent 任务
- analysis_results: 分析结果

对话表：
- conversations: 对话会话
- messages: 对话消息

评测表：
- evaluation_records: 评测记录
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
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class User(Base):
    __tablename__ = "users"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    username: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    is_admin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    subscription: Mapped[UserSubscription | None] = relationship(
        foreign_keys="UserSubscription.user_id", lazy="selectin", uselist=False,
        cascade="all, delete-orphan", passive_deletes=True,
    )
    knowledge_preference: Mapped[UserKnowledgePreference | None] = relationship(
        lazy="selectin", uselist=False, cascade="all, delete-orphan", passive_deletes=True,
    )


class UserKnowledgePreference(Base):
    __tablename__ = "user_knowledge_preferences"
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True,
    )
    provider: Mapped[str] = mapped_column(String(16), nullable=False, default="ima")


class UserSubscription(Base):
    """Server-owned subscription entitlement; payment providers can update this later."""
    __tablename__ = "user_subscriptions"
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True,
    )
    plan: Mapped[str] = mapped_column(String(16), nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    granted_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class SubscriptionAudit(Base):
    __tablename__ = "subscription_audit"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), index=True)
    actor_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"))
    previous_plan: Mapped[str] = mapped_column(String(16))
    plan: Mapped[str] = mapped_column(String(16))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AuthSession(Base):
    __tablename__ = "auth_sessions"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"),
                                               index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)


class CreditWallet(Base):
    """Integer milli-points; the database, never the browser, owns the balance."""
    __tablename__ = "credit_wallets"
    __table_args__ = (
        CheckConstraint("balance_units >= 0", name="credit_balance_nonnegative"),
        CheckConstraint("reserved_units >= 0 AND reserved_units <= balance_units", name="credit_reserve_valid"),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True,
    )
    balance_units: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    reserved_units: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    last_checkin_date: Mapped[date | None] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CreditEntry(Base):
    """One durable receipt per award/model attempt, including an expiring reservation."""
    __tablename__ = "credit_entries"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    idempotency_key: Mapped[str] = mapped_column(String(180), unique=True, nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    delta_units: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    reserved_units: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    model: Mapped[str | None] = mapped_column(String(160))
    operation: Mapped[str | None] = mapped_column(String(160))
    input_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    usage_source: Mapped[str | None] = mapped_column(String(24))
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"),
    )
    note: Mapped[str | None] = mapped_column(Text)
    units_per_token: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    balance_after_units: Mapped[int | None] = mapped_column(BigInteger)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RateLimitBucket(Base):
    __tablename__ = "rate_limit_buckets"
    key: Mapped[str] = mapped_column(String(160), primary_key=True)
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    count: Mapped[int] = mapped_column(Integer, nullable=False)


class OperationLease(Base):
    __tablename__ = "operation_leases"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    owner_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"),
                                                index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)



class ChatGenerationLease(Base):
    __tablename__ = "chat_generation_leases"
    conversation_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True),
        ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True)
    token: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)


class MobileJob(Base):
    """Durable request identity and fenced execution; never stores credentials or input payloads."""
    __tablename__ = "mobile_jobs"
    __table_args__ = (
        CheckConstraint("status IN ('queued','running','completed','paused','failed','cancelled')",
                        name="mobile_job_status_valid"),
    )
    owner_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True,
    )
    client_request_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    request_signature: Mapped[str] = mapped_column(String(64), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    run_id: Mapped[str | None] = mapped_column(String(64))
    message: Mapped[str] = mapped_column(String(600), nullable=False, default="任务已提交")
    error: Mapped[str] = mapped_column(String(600), nullable=False, default="")
    result: Mapped[dict | None] = mapped_column(JSONB)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    lease_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# ----------------------------------------------------------------------
# 文档和任务模型（原有 + Hash 校验更新）
# ----------------------------------------------------------------------


class Document(Base):
    """用户上传的简历、JD 或知识文档。"""

    __tablename__ = "documents"
    owner_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True)
    visibility: Mapped[str] = mapped_column(String(16), nullable=False, default="private", server_default="private", index=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    publication_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    published_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"))
    __table_args__ = (
        CheckConstraint("visibility IN ('private', 'public')", name="ck_document_visibility"),
        CheckConstraint("visibility <> 'public' OR document_type = 'knowledge'", name="ck_public_knowledge_only"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    filename: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
    )

    document_type: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        index=True,
    )

    minio_object_key: Mapped[str] = mapped_column(
        String(500),
        nullable=False,
        unique=True,
    )

    # ==========================================
    # ✨ 新增：Hash 字段，用于实现增量更新与秒传机制
    # ==========================================
    file_hash: Mapped[str | None] = mapped_column(
        String(64),
        index=True,
        nullable=True,
        comment="文件的 SHA-256 哈希值",
    )

    status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        index=True,
    )
    processing_stage: Mapped[str] = mapped_column(String(32), nullable=False, default="completed", server_default="completed")
    processing_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    chunk_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
    )

    error_message: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class DocumentDeletion(Base):
    """Cleanup outbox survives removal of the document and its parse/index/job rows."""
    __tablename__ = "document_deletions"
    __table_args__ = (
        CheckConstraint("status IN ('pending','running','completed')", name="document_deletion_status_valid"),
    )
    document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    owner_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), index=True,
    )
    object_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    bucket: Mapped[str] = mapped_column(String(255), nullable=False)
    vector_collection: Mapped[str | None] = mapped_column(String(255))
    vectors_deleted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    object_deleted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    lease_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    error_code: Mapped[str | None] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ToolSession(Base):
    """Server-bound execution allowance and resumable research plan."""
    __tablename__ = 'tool_sessions'
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey('users.id', ondelete='CASCADE'), index=True)
    scope_type: Mapped[str] = mapped_column(String(24))
    scope_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), index=True)
    web_authorized: Mapped[bool] = mapped_column(Boolean, default=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    web_attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer)
    max_web_attempts: Mapped[int] = mapped_column(Integer)
    deadline: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    plan: Mapped[dict] = mapped_column(JSONB, default=dict)
    blocked_code: Mapped[str | None] = mapped_column(String(64))
    plan_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    plan_lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ToolAttempt(Base):
    """One receipt for every outbound attempt; no raw arguments or secrets."""
    __tablename__ = 'tool_attempts'
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey('tool_sessions.id', ondelete='CASCADE'), index=True)
    tool: Mapped[str] = mapped_column(String(80))
    provider: Mapped[str] = mapped_column(String(40))
    args_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(24), default='running')
    error_code: Mapped[str | None] = mapped_column(String(64))
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    result_count: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class DocumentJob(Base):
    """Transactional outbox and execution lease; broker messages contain only identity/version."""
    __tablename__ = "document_jobs"
    document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    generation: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    fingerprint: Mapped[str | None] = mapped_column(String(64))
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)


class DocumentParse(Base):
    """Versioned parsing sidecar, compatible with existing document/index schemas."""
    __tablename__ = "document_parses"
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True
    )
    pipeline_version: Mapped[str] = mapped_column(String(64), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    blocks: Mapped[list] = mapped_column(JSONB, nullable=False)
    chunks: Mapped[list] = mapped_column(JSONB, nullable=False)
    parents: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    chunking_config: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")


class DocumentSearchIndex(Base):
    """Durable index queue. Uncommitted/failed vectors are never eligible for retrieval."""
    __tablename__ = "document_search_indexes"
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True,
    )
    signature: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    error_message: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class AgentRun(Base):
    """Agent 任务执行记录。"""

    __tablename__ = "agent_runs"
    owner_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True)

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    task_type: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        index=True,
    )

    status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        index=True,
    )

    input_data: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
    )

    result_data: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
    )

    error_message: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    # 🌟 修复点：添加 lazy="selectin" 防范异步延迟加载崩溃
    analysis_result: Mapped[AnalysisResult | None] = relationship(
        back_populates="run",
        uselist=False,
        lazy="selectin",
    )


class LocalInferenceLease(Base):
    """Cross-process admission for memory-bound native inference, separate from user quotas."""
    __tablename__ = "local_inference_leases"
    resource: Mapped[str] = mapped_column(String(32), primary_key=True)
    token: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class LocalInferenceWaiter(Base):
    """Bounded FIFO for the project's local models, shared by API and workers."""
    __tablename__ = "local_inference_waiters"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)


class MockInterviewSession(Base):
    """An owned practice session; questions/answers survive refresh and server restart."""
    __tablename__ = "mock_interview_sessions"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    source_plan_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_runs.id", ondelete="SET NULL"))
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    questions: Mapped[list] = mapped_column(JSONB, nullable=False)
    turns: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lease_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AnalysisResult(Base):
    """Agent 分析结果（简历、JD、匹配报告等）。"""

    __tablename__ = "analysis_results"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "agent_runs.id",
            ondelete="CASCADE",
        ),
        nullable=False,
        unique=True,
        index=True,
    )

    resume_analysis: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
    )

    job_analysis: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
    )

    match_report: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
    )

    interview_plan: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
    )

    learning_plan: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    # 🌟 修复点：添加 lazy="selectin" 防范异步延迟加载崩溃
    run: Mapped[AgentRun] = relationship(
        back_populates="analysis_result",
        lazy="selectin",
    )


# ----------------------------------------------------------------------
# 对话历史模型 ⭐ 新增
# ----------------------------------------------------------------------


class Conversation(Base):
    """对话会话。"""

    __tablename__ = "conversations"
    owner_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True)

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    user_id: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
        index=True,
        comment="用户标识（可选）",
    )

    title: Mapped[str] = mapped_column(
        String(200),
        nullable=False,
        default="新对话",
        comment="对话标题（自动生成或用户设置）",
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
        comment="使用的模型",
    )

    message_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        comment="消息数量",
    )

    context_summary: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="由摘要模型生成的历史上下文摘要",
    )

    summary_until_message_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
        comment="摘要已经覆盖到的最后一条消息",
    )

    summary_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
        comment="摘要版本号",
    )

    meta_data: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        comment="额外元数据",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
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

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    role: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        comment="user, assistant, system",
    )

    content: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="消息内容",
    )

    tokens: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        comment="token 数量",
    )

    meta_data: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        comment="额外元数据（如模型参数、延迟等）",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    # 🌟 修复点：添加 lazy="selectin" 防范异步延迟加载崩溃
    conversation: Mapped[Conversation] = relationship(
        back_populates="messages",
        lazy="selectin",
    )


# ----------------------------------------------------------------------
# 评测记录模型 ⭐ 新增
# ----------------------------------------------------------------------


class EvaluationRecord(Base):
    """评测记录持久化。"""

    __tablename__ = "evaluation_records"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    experiment_name: Mapped[str] = mapped_column(
        String(200),
        nullable=False,
        index=True,
        comment="实验名称",
    )

    config_name: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        index=True,
        comment="配置名称",
    )

    dataset_name: Mapped[str] = mapped_column(
        String(200),
        nullable=False,
        comment="数据集名称",
    )

    test_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="测试总数",
    )

    success_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="成功数量",
    )

    failure_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="失败数量",
    )

    duration: Mapped[float] = mapped_column(
        nullable=False,
        comment="总耗时（秒）",
    )

    metrics: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        comment="平均指标",
    )

    config: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        comment="评测配置",
    )

    results: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        comment="详细结果",
    )

    report_path: Mapped[str | None] = mapped_column(
        String(500),
        nullable=True,
        comment="HTML 报告路径",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
