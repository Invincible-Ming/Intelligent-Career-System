"""Isolated PostgreSQL fixtures; never modify application-owned records."""
import os
import uuid
from pathlib import Path

import pytest_asyncio
from dotenv import dotenv_values
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core import database
from app.core.config import settings
from app.core.database import Base
from app.security import auth
from app.services import execution_tracing, local_inference, tts_admission


@pytest_asyncio.fixture
async def db(monkeypatch, tmp_path):
    schema = "test_tts_" + uuid.uuid4().hex
    # Tests alone need DDL to create/drop isolated schemas. Production settings
    # never read this file. CI can supply a dedicated disposable test database.
    admin_file = Path(__file__).resolve().parents[2] / "deploy/.local/database-admin.env"
    test_url = os.environ.get("CAREER_TEST_DATABASE_URL")
    if not test_url and admin_file.is_file() and not admin_file.stat().st_mode & 0o077:
        test_url = dotenv_values(admin_file).get("DATABASE_URL")
    engine = create_async_engine(test_url or settings.DATABASE_URL,
                                 execution_options={"schema_translate_map": {None: schema}})
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))  # noqa: S608 - generated UUID only
            await connection.run_sync(Base.metadata.create_all)
            from psycopg import sql
            from sqlalchemy.engine import make_url
            runtime_role = sql.Identifier(make_url(settings.DATABASE_URL).username).as_string()
            # A crash/restart subprocess intentionally uses runtime credentials.
            await connection.execute(text(f'GRANT USAGE ON SCHEMA "{schema}" TO {runtime_role}'))
            await connection.execute(text(f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA "{schema}" TO {runtime_role}'))
        factory = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(tts_admission, "AsyncSessionLocal", factory)
        monkeypatch.setattr(auth, "AsyncSessionLocal", factory)
        monkeypatch.setattr(database, "AsyncSessionLocal", factory)
        monkeypatch.setattr(execution_tracing, "AsyncSessionLocal", factory)
        monkeypatch.setattr(local_inference, "AsyncSessionLocal", factory)
        monkeypatch.setattr(settings, 'ASR_WORKER_SOCKET', str(tmp_path / 'absent-asr.sock'))
        monkeypatch.setattr(settings, 'TTS_WORKER_SOCKET', str(tmp_path / 'absent-tts.sock'))

        async def no_handoff(*_, **kwargs):
            return None

        monkeypatch.setattr(local_inference, "prepare_runtime", no_handoff)
        monkeypatch.setattr(local_inference, "recover_runtime", no_handoff)
        monkeypatch.setattr(settings, "TTS_REQUESTS_PER_MINUTE", 100)
        monkeypatch.setattr(settings, "TTS_REQUESTS_PER_DAY", 1000)
        monkeypatch.setattr(settings, "TTS_MAX_CONCURRENT_REQUESTS", 2)
        monkeypatch.setattr(settings, "MAX_CONCURRENT_OPERATIONS", 2)
        yield factory
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))  # noqa: S608
        await engine.dispose()

