"""
PostgreSQL 异步连接配置与状态检查点池。
"""

import logging
from collections.abc import AsyncGenerator

from psycopg_pool import AsyncConnectionPool
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.core.config import settings
from app.core.logging_setup import log_event

logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    """所有 ORM 模型的基类。"""

    pass


# =====================================================================
# 1. SQLAlchemy ORM 引擎配置
# =====================================================================
_engine_kwargs: dict = {
    "echo": False,  # 不在 SQL 调试日志中记录认证散列或用户资料。
    "pool_pre_ping": True,
}
if not str(settings.DATABASE_URL).startswith("sqlite"):
    _engine_kwargs.update(pool_size=12, max_overflow=20, pool_recycle=1800)

engine = create_async_engine(settings.DATABASE_URL, **_engine_kwargs)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)

# =====================================================================
# 2. LangGraph 专用检查点连接池 (Checkpointer Pool)
# =====================================================================
# psycopg 驱动要求协议头为 postgresql://，且在 Mac 下避免 localhost 解析为 ::1 (IPv6)
_raw_url = str(settings.DATABASE_URL)
PSYCOPG_DATABASE_URL = (
    _raw_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    .replace("@localhost:", "@127.0.0.1:")
    .replace("@localhost/", "@127.0.0.1/")
)

checkpointer_pool = AsyncConnectionPool(
    conninfo=PSYCOPG_DATABASE_URL,
    max_size=20,
    open=False,  # 🌟 关键：延迟打开，避免在 import 模块阶段提前连接导致 pool-1 报错
    kwargs={
        "autocommit": True,  # LangGraph Saver 状态持久化的硬性要求
        "prepare_threshold": 0,  # 避免连接复用时的预编译冲突
    },
)


# =====================================================================
# 3. 依赖注入与数据库生命周期管理
# =====================================================================
async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """为 FastAPI 请求提供数据库会话。"""

    async with AsyncSessionLocal() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


async def migrate_task_recovery(connection):
    """Add a separate recovery budget without resetting existing risky history."""
    from sqlalchemy import text

    # Preserve the old budget conservatively for existing tasks. Safe credit
    # refusals can always resume; subsequent refusals never consume this counter.
    await connection.execute(text("""DO $$ BEGIN
        IF NOT EXISTS (SELECT 1 FROM information_schema.columns
            WHERE table_schema = current_schema() AND table_name = 'mobile_jobs'
            AND column_name = 'recovery_failures') THEN
            ALTER TABLE mobile_jobs ADD COLUMN recovery_failures INTEGER NOT NULL DEFAULT 0;
            UPDATE mobile_jobs SET recovery_failures = greatest(attempt_count -
                CASE WHEN status IN ('running','queued') OR failure_code IN
                ('insufficient_credits','daily_budget') THEN 1 ELSE 0 END, 0);
        END IF;
    END $$"""))
    await connection.execute(text("""UPDATE mobile_jobs SET retry_required = true
        WHERE status = 'failed' AND NOT cancel_requested
        AND failure_code IN ('insufficient_credits','daily_budget')
        AND payload IS NOT NULL AND payload <> 'null'::jsonb AND NOT retry_required"""))


async def migrate_public_wiki(connection):
    from sqlalchemy import text

    await connection.execute(text("ALTER TABLE public_wiki_pages ADD COLUMN IF NOT EXISTS needs_rebuild BOOLEAN NOT NULL DEFAULT FALSE"))
    await connection.execute(text("ALTER TABLE public_wiki_pages ADD COLUMN IF NOT EXISTS paragraph_sources JSONB NOT NULL DEFAULT '[]'::jsonb"))
    await connection.execute(text("ALTER TABLE public_wiki_pages ADD COLUMN IF NOT EXISTS redirect_slug VARCHAR(128)"))
    await connection.execute(text("ALTER TABLE public_wiki_ingestions ADD COLUMN IF NOT EXISTS auto_queued BOOLEAN NOT NULL DEFAULT FALSE"))


async def sync_table_comments(connection) -> None:
    """将 ORM 模型表/字段及 LangGraph 检查点表的中文注释幂等写入 PostgreSQL。"""
    if connection.dialect.name != "postgresql":
        return

    from sqlalchemy import text

    from app.core import models  # noqa: F401

    preparer = connection.dialect.identifier_preparer

    def sql_literal(value: str) -> str:
        return "'" + value.replace("'", "''") + "'"

    for table in Base.metadata.sorted_tables:
        q_table = preparer.quote(table.name)
        if table.comment:
            await connection.execute(text(f"COMMENT ON TABLE {q_table} IS {sql_literal(table.comment)}"))
        for column in table.columns:
            if column.comment:
                q_col = preparer.quote(column.name)
                await connection.execute(text(f"COMMENT ON COLUMN {q_table}.{q_col} IS {sql_literal(column.comment)}"))

    langgraph_tables = {
        "checkpoint_migrations": "LangGraph 检查点表结构迁移版本记录表",
        "checkpoints": "LangGraph PostgresSaver 工作流状态检查点主表（服务于同步/流式接口恢复）",
        "checkpoint_blobs": "LangGraph PostgresSaver 检查点状态二进制序列化分片表",
        "checkpoint_writes": "LangGraph PostgresSaver 检查点待提交节点中间写入记录表",
    }
    langgraph_columns = {
        ("checkpoint_migrations", "v"): "已执行的检查点数据库迁移版本号",
        ("checkpoints", "thread_id"): "工作流线程 ID（对应 agent_runs.id）",
        ("checkpoints", "checkpoint_ns"): "子图检查点命名空间",
        ("checkpoints", "checkpoint_id"): "检查点唯一递增标识 ID",
        ("checkpoints", "parent_checkpoint_id"): "上一级父检查点 ID",
        ("checkpoints", "type"): "检查点负载序列化类型标识",
        ("checkpoints", "checkpoint"): "工作流完整节点状态快照 JSON",
        ("checkpoints", "metadata"): "检查点步数、来源与写入元数据 JSON",
        ("checkpoint_blobs", "thread_id"): "工作流线程 ID",
        ("checkpoint_blobs", "checkpoint_ns"): "子图检查点命名空间",
        ("checkpoint_blobs", "channel"): "LangGraph 状态通道名称",
        ("checkpoint_blobs", "version"): "状态通道版本号",
        ("checkpoint_blobs", "type"): "二进制数据编码类型（empty/msgpack 等）",
        ("checkpoint_blobs", "blob"): "序列化后的状态通道二进制数据",
        ("checkpoint_writes", "thread_id"): "工作流线程 ID",
        ("checkpoint_writes", "checkpoint_ns"): "子图检查点命名空间",
        ("checkpoint_writes", "checkpoint_id"): "所属检查点 ID",
        ("checkpoint_writes", "task_id"): "产生本次写入的任务节点 ID",
        ("checkpoint_writes", "idx"): "同一任务内的写入顺序序号",
        ("checkpoint_writes", "channel"): "写入的目标状态通道名称",
        ("checkpoint_writes", "type"): "写入负载序列化类型标识",
        ("checkpoint_writes", "blob"): "序列化后的写入数据二进制负载",
        ("checkpoint_writes", "task_path"): "嵌套子图任务调用路径",
    }
    rows = (await connection.execute(text("""
        SELECT table_name, column_name
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name IN ('checkpoint_migrations', 'checkpoints', 'checkpoint_blobs', 'checkpoint_writes')
    """))).all()
    present_tables = {row[0] for row in rows}
    for table_name in sorted(present_tables):
        q_table = preparer.quote(table_name)
        table_comment = langgraph_tables.get(table_name)
        if table_comment:
            await connection.execute(text(f"COMMENT ON TABLE {q_table} IS {sql_literal(table_comment)}"))
    for table_name, column_name in rows:
        comment = langgraph_columns.get((table_name, column_name))
        if comment:
            q_table = preparer.quote(table_name)
            q_col = preparer.quote(column_name)
            await connection.execute(text(f"COMMENT ON COLUMN {q_table}.{q_col} IS {sql_literal(comment)}"))


async def init_database() -> None:
    """初始化数据库表并开启 LangGraph 连接池。"""

    # 1. 启动检查点异步连接池
    if checkpointer_pool.closed:
        await checkpointer_pool.open()

    if not settings.DATABASE_AUTO_MIGRATE:
        # Runtime credentials have DML privileges only. Check every mapped
        # column without performing DDL; fail clearly on a stale schema.
        from sqlalchemy import select, text

        from app.core import models  # noqa: F401
        async with engine.connect() as connection:
            elevated = await connection.scalar(text(
                "SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls "
                "FROM pg_roles WHERE rolname=current_user"
            ))
            if elevated:
                raise RuntimeError("API/Worker 必须使用受限数据库账号，请运行独立迁移脚本后再启动")
            for table in Base.metadata.sorted_tables:
                await connection.execute(select(table).limit(0))
        return

    # 2. 导入模型并同步建表
    from sqlalchemy import text

    from app.core import models  # noqa: F401

    async with engine.begin() as connection:
        # HTTP processes and Workers can boot together. Serialize additive DDL across processes.
        await connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('career:schema:init', 0))"))
        await connection.run_sync(Base.metadata.create_all)
        await migrate_public_wiki(connection)
        await connection.execute(text("ALTER TABLE task_workspaces ADD COLUMN IF NOT EXISTS source_hash VARCHAR(64) NOT NULL DEFAULT ''"))
        await connection.execute(text("ALTER TABLE task_workspaces ADD COLUMN IF NOT EXISTS bundle VARCHAR(16) NOT NULL DEFAULT 'core'"))
        await connection.execute(text("ALTER TABLE documents ADD COLUMN IF NOT EXISTS visibility VARCHAR(16) NOT NULL DEFAULT 'private'"))
        await connection.execute(text("ALTER TABLE documents ADD COLUMN IF NOT EXISTS published_at TIMESTAMPTZ"))
        await connection.execute(text("ALTER TABLE documents ADD COLUMN IF NOT EXISTS publication_requested BOOLEAN NOT NULL DEFAULT FALSE"))
        await connection.execute(text("ALTER TABLE documents ADD COLUMN IF NOT EXISTS published_by UUID REFERENCES users(id) ON DELETE SET NULL"))
        await connection.execute(text("CREATE INDEX IF NOT EXISTS ix_documents_visibility ON documents(visibility)"))
        for statement in (
            """DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_document_visibility' AND conrelid = 'documents'::regclass) THEN
                    ALTER TABLE documents ADD CONSTRAINT ck_document_visibility CHECK (visibility IN ('private', 'public'));
                END IF; END $$""",
            """DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_public_knowledge_only' AND conrelid = 'documents'::regclass) THEN
                    ALTER TABLE documents ADD CONSTRAINT ck_public_knowledge_only CHECK (visibility <> 'public' OR document_type = 'knowledge');
                END IF; END $$""",
        ):
            await connection.execute(text(statement))
        await connection.execute(text("ALTER TABLE documents ADD COLUMN IF NOT EXISTS processing_stage VARCHAR(32) NOT NULL DEFAULT 'completed'"))
        await connection.execute(text("ALTER TABLE documents ADD COLUMN IF NOT EXISTS processing_attempts INTEGER NOT NULL DEFAULT 0"))
        if settings.DOCUMENT_QUEUE_ENABLED:
            # Upgrade interrupted legacy uploads too; their original files already exist in MinIO.
            await connection.execute(text("""
                INSERT INTO document_jobs (document_id, kind, generation, status, attempts, next_attempt_at)
                SELECT id, 'parse', 1, 'pending', 0, now() FROM documents WHERE status = 'processing'
                ON CONFLICT (document_id, kind) DO NOTHING
            """))
        await connection.execute(text(
            "ALTER TABLE document_parses ADD COLUMN IF NOT EXISTS parents JSONB NOT NULL DEFAULT '[]'::jsonb"
        ))
        await connection.execute(text(
            "ALTER TABLE document_parses ADD COLUMN IF NOT EXISTS chunking_config JSONB NOT NULL DEFAULT '{}'::jsonb"
        ))
        for table in ("documents", "agent_runs", "conversations"):
            await connection.execute(
                text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS owner_id UUID REFERENCES users(id)"))
            await connection.execute(text(f"CREATE INDEX IF NOT EXISTS ix_{table}_owner_id ON {table}(owner_id)"))
            # table 仅来自上面的三个固定表名，不接收请求输入。
            legacy_query = f"SELECT EXISTS(SELECT 1 FROM {table} WHERE owner_id IS NULL)"  # noqa: S608
            has_legacy = (await connection.execute(text(legacy_query))).scalar()
            if not has_legacy:
                await connection.execute(text(f"ALTER TABLE {table} ALTER COLUMN owner_id SET NOT NULL"))
        await connection.execute(text("ALTER TABLE conversations ADD COLUMN IF NOT EXISTS context_summary TEXT"))
        await connection.execute(
            text("ALTER TABLE conversations ADD COLUMN IF NOT EXISTS pinned BOOLEAN NOT NULL DEFAULT FALSE"))
        await connection.execute(
            text("ALTER TABLE conversations ADD COLUMN IF NOT EXISTS summary_until_message_id UUID"))
        await connection.execute(
            text("ALTER TABLE conversations ADD COLUMN IF NOT EXISTS summary_version INTEGER NOT NULL DEFAULT 0"))
        await connection.execute(text(
            "ALTER TABLE credit_entries ADD COLUMN IF NOT EXISTS actor_id UUID REFERENCES users(id) ON DELETE SET NULL"
        ))
        await connection.execute(text("ALTER TABLE credit_entries ADD COLUMN IF NOT EXISTS note TEXT"))
        await connection.execute(text("DELETE FROM auth_sessions WHERE expires_at < now()"))
        await connection.execute(text("ALTER TABLE mobile_jobs ADD COLUMN IF NOT EXISTS payload JSONB"))
        await connection.execute(text("ALTER TABLE mobile_jobs ADD COLUMN IF NOT EXISTS attempt_count INTEGER NOT NULL DEFAULT 0"))
        await connection.execute(text("ALTER TABLE mobile_jobs ADD COLUMN IF NOT EXISTS model_calls INTEGER NOT NULL DEFAULT 0"))
        await connection.execute(text("ALTER TABLE mobile_jobs ADD COLUMN IF NOT EXISTS retry_required BOOLEAN NOT NULL DEFAULT false"))
        await connection.execute(text("ALTER TABLE mobile_jobs ADD COLUMN IF NOT EXISTS failure_code VARCHAR(32) NOT NULL DEFAULT ''"))
        # Leave pre-migration queue starts unknown; do not invent historical waits.
        await connection.execute(text("ALTER TABLE mobile_jobs ADD COLUMN IF NOT EXISTS queued_at TIMESTAMPTZ"))
        await connection.execute(text("ALTER TABLE mobile_jobs ALTER COLUMN queued_at SET DEFAULT clock_timestamp()"))
        await connection.execute(text("ALTER TABLE credit_entries ADD COLUMN IF NOT EXISTS execution_id VARCHAR(80)"))
        await connection.execute(text("ALTER TABLE credit_entries ADD COLUMN IF NOT EXISTS span_id UUID"))
        await connection.execute(text("CREATE INDEX IF NOT EXISTS ix_credit_entries_execution_id ON credit_entries(execution_id)"))
        await connection.execute(text("ALTER TABLE conversations ADD COLUMN IF NOT EXISTS task_brief JSONB NOT NULL DEFAULT '{}'"))
        await migrate_task_recovery(connection)
        await connection.execute(text("ALTER TABLE task_checkpoints ADD COLUMN IF NOT EXISTS manifest JSONB NOT NULL DEFAULT '{}'"))
        await connection.execute(text("ALTER TABLE document_jobs ADD COLUMN IF NOT EXISTS dispatch_token UUID"))
        await connection.execute(text("ALTER TABLE document_jobs ADD COLUMN IF NOT EXISTS dispatch_until TIMESTAMPTZ"))
        await connection.execute(text("CREATE INDEX IF NOT EXISTS ix_mobile_jobs_status_created ON mobile_jobs(status, created_at)"))
        await connection.execute(text("CREATE INDEX IF NOT EXISTS ix_mobile_jobs_run_id ON mobile_jobs(run_id)"))
        await connection.execute(text("DELETE FROM operation_leases WHERE expires_at < now()"))
        await connection.execute(text("DELETE FROM rate_limit_buckets WHERE window_start < now() - interval '2 days'"))
        if connection.dialect.name == "postgresql":
            await connection.execute(text("DROP VIEW IF EXISTS mcp_safe.evaluation_summary"))
            for obsolete in (
                "user_knowledge_preferences",
                "subscription_audit",
                "user_subscriptions",
                "evaluation_records",
                "analysis_results",
            ):
                await connection.execute(text(f"DROP TABLE IF EXISTS {obsolete} CASCADE"))
        await sync_table_comments(connection)


async def check_database() -> bool:
    """检查 PostgreSQL 是否可以正常访问。"""

    from sqlalchemy import text

    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
        return True
    except Exception as exc:
        # 健康检查失败必须留痕：否则「服务不可用」在日志里毫无线索。
        log_event(
            logger,
            logging.ERROR,
            "PostgreSQL 健康检查失败",
            error=type(exc).__name__,
        )
        return False


async def close_database() -> None:
    """关闭数据库连接池（同时释放 SQLAlchemy 引擎与 LangGraph 连接池）。"""

    await engine.dispose()
    if not checkpointer_pool.closed:
        await checkpointer_pool.close()
