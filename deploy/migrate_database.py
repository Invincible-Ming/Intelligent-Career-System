"""Run schema migrations with local administrative credentials, never in API/Worker env."""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
ADMIN = ROOT / "deploy/.local/database-admin.env"


async def migrate():
    if not ADMIN.is_file() or ADMIN.stat().st_mode & 0o077:
        raise RuntimeError("先运行 deploy/harden_local_storage.py；管理凭证文件权限必须为 0600")
    config = dotenv_values(ADMIN)
    os.chdir(ROOT / "backend")
    sys.path.insert(0, str(ROOT / "backend"))
    from psycopg import sql
    from sqlalchemy import text

    # Settings intentionally ignores shell env. Override only this short-lived
    # process's settings instance before database/workflow modules import it.
    from app.core import config as app_config
    app_config.settings = app_config.Settings(DATABASE_URL=config["DATABASE_URL"], DATABASE_AUTO_MIGRATE=True)
    from app.core.database import close_database, engine, init_database, sync_table_comments
    try:
        await init_database()
        from app.agents.workflow import init_workflow
        await init_workflow()
        role = config["RUNTIME_ROLE"]
        # Identifier is quoted even though setup generates a fixed role name.
        quoted = sql.Identifier(role).as_string()
        async with engine.begin() as connection:
            await sync_table_comments(connection)
            await connection.execute(text(f"GRANT USAGE ON SCHEMA public TO {quoted}"))
            await connection.execute(text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {quoted}"))
            await connection.execute(text(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {quoted}"))
            await connection.execute(text(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {quoted}"))
            await connection.execute(text(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO {quoted}"))
    finally:
        await close_database()


if __name__ == "__main__":
    try:
        asyncio.run(migrate())
        print("数据库迁移完成；API 和 Worker 继续使用受限业务账号。")
    except Exception as exc:
        # Driver errors can contain connection strings. Do not dump them.
        print(f"数据库迁移失败（{type(exc).__name__}），未打印连接凭证。", file=sys.stderr)
        sys.exit(1)
