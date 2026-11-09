"""Isolated PostgreSQL fixtures; never modify application-owned records."""
import uuid

import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core import database
from app.core.config import settings
from app.core.database import Base
from app.security import auth
from app.services import local_inference, tts_admission


@pytest_asyncio.fixture
async def db(monkeypatch):
    schema = "test_tts_" + uuid.uuid4().hex
    engine = create_async_engine(settings.DATABASE_URL,
                                 execution_options={"schema_translate_map": {None: schema}})
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))  # noqa: S608 - generated UUID only
            await connection.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(tts_admission, "AsyncSessionLocal", factory)
        monkeypatch.setattr(auth, "AsyncSessionLocal", factory)
        monkeypatch.setattr(database, "AsyncSessionLocal", factory)
        monkeypatch.setattr(local_inference, "AsyncSessionLocal", factory)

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

