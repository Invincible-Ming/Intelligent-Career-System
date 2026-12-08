import asyncio
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from redis.exceptions import ConnectionError
from sqlalchemy import func, select

from app.api import auth_api
from app.core.config import settings
from app.core.database import get_db
from app.core.models import CreditWallet, User
from app.services import registration_bloom


class MemoryBitmap:
    def __init__(self):
        self.bits = set()
        self.always_hit = False
        self.unavailable = False

    async def execute_command(self, command, key, *args):
        assert key == registration_bloom.KEY
        if self.unavailable:
            raise ConnectionError("Redis unavailable")
        if command == "BITFIELD_RO":
            return [int(self.always_hit or offset in self.bits) for offset in args[2::3]]
        assert command == "BITFIELD"
        self.bits.update(args[2::4])
        return [0] * registration_bloom.HASH_COUNT


@pytest_asyncio.fixture
async def registration(db, monkeypatch):
    bitmap = MemoryBitmap()
    hashes = []

    async def database():
        async with db() as session:
            yield session

    def hash_password(password):
        hashes.append(password)
        return "test-password-hash"

    monkeypatch.setattr(registration_bloom, "get_redis", lambda: bitmap)
    monkeypatch.setattr(auth_api, "hash_password", hash_password)
    monkeypatch.setattr(settings, "AUTH_REGISTRATION_ENABLED", True)
    monkeypatch.setattr(settings, "CREDITS_INITIAL_POINTS", 0)
    app = FastAPI()
    app.include_router(auth_api.router)
    app.dependency_overrides[get_db] = database
    app.dependency_overrides[auth_api.anonymous_auth_limit] = lambda: None
    app.dependency_overrides[auth_api.registration_limit] = lambda: None
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as client:
        async def register(username):
            return await client.post("/auth/register", json={
                "username": username, "password": "synthetic-password",
            })
        yield register, bitmap, hashes


@pytest.mark.asyncio
async def test_existing_name_warms_the_filter_and_repeated_attempt_skips_password_hash(db, registration):
    register, _, hashes = registration
    async with db() as session:
        session.add(User(username="legacy_user", password_hash=uuid4().hex))
        await session.commit()

    assert (await register("Legacy_User")).status_code == 409
    assert await registration_bloom.might_contain("legacy_user")
    assert (await register("LEGACY_USER")).status_code == 409
    assert len(hashes) == 1


@pytest.mark.asyncio
async def test_false_positive_still_allows_registration_and_warms_after_commit(registration):
    register, bitmap, hashes = registration
    bitmap.always_hit = True
    assert (await register("New_User")).status_code == 201
    bitmap.always_hit = False
    assert await registration_bloom.might_contain("new_user")
    assert (await register("new_user")).status_code == 409
    assert len(hashes) == 1


@pytest.mark.asyncio
async def test_concurrent_registrations_stay_unique_when_redis_is_down(db, registration):
    register, bitmap, _ = registration
    bitmap.unavailable = True
    replies = await asyncio.gather(register("Race_User"), register("race_user"))
    assert sorted(reply.status_code for reply in replies) == [201, 409]
    async with db() as session:
        assert await session.scalar(select(func.count()).select_from(User)) == 1
        assert await session.scalar(select(func.count()).select_from(CreditWallet)) == 1
