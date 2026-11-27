"""Credit refusals, shared spend limits and credential-safe logs."""
import asyncio
import logging
import sys
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from test_task_worker import nodes, seed

from app.agents import workflow
from app.core.config import settings
from app.core.logging_setup import CredentialLogFilter
from app.core.models import CreditEntry, CreditWallet, MobileJob, OperationLease, TaskStep, User
from app.security.auth import consume_limits, registration_limit
from app.services import credits
from app.services.credits import DailyModelBudgetExceeded, InsufficientCredits, ModelCharge, billing_scope
from app.services.task_runtime import TaskRuntime


@pytest.mark.asyncio
async def test_insufficient_credit_ends_worker_and_safe_retry_reuses_steps(db, monkeypatch):
    store, owner, _, payload = await seed(db)
    counts = nodes(monkeypatch)
    original = workflow.match_agent

    async def refuse(*args, **kwargs):
        raise InsufficientCredits()

    monkeypatch.setattr(workflow, "match_agent", refuse)
    identifier = uuid.uuid4()
    await store.enqueue(owner, identifier, "match", payload)
    await TaskRuntime(await store.claim_next(), store).execute()
    job = await store.load(owner, identifier)
    assert job["status"] == "failed" and job["failure_code"] == "insufficient_credits"
    assert job["retry_required"] and "积分不足" in job["error"]
    async with db() as s:
        assert await s.scalar(select(func.count()).select_from(OperationLease)) == 0
        assert await s.scalar(select(func.count()).select_from(TaskStep).where(TaskStep.status == "running")) == 0
        row = await s.get(MobileJob, (owner, identifier))
        row.lease_until = datetime.now(UTC) - timedelta(minutes=1)
        await s.commit()
    assert await store.recover() == 0
    monkeypatch.setattr(workflow, "match_agent", original)
    await store.retry(owner, identifier)
    await TaskRuntime(await store.claim_next(), store).execute()
    assert counts["resume"] == counts["jd"] == counts["match"] == 1
    assert (await store.load(owner, identifier))["status"] == "completed"


@pytest.mark.asyncio
async def test_refusal_after_paid_node_work_still_needs_consent(db, monkeypatch):
    store, owner, _, payload = await seed(db)
    nodes(monkeypatch)

    async def partial(*args, **kwargs):
        credits.credit_actor.get().summary.settled(uuid.uuid4(), "settled", 1)
        raise InsufficientCredits()

    monkeypatch.setattr(workflow, "match_agent", partial)
    identifier = uuid.uuid4()
    await store.enqueue(owner, identifier, "match", payload)
    await TaskRuntime(await store.claim_next(), store).execute()
    assert (await store.load(owner, identifier))["failure_code"] == "uncertain"
    with pytest.raises(HTTPException) as error:
        await store.retry(owner, identifier)
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_global_daily_spend_serializes_parallel_users(db, monkeypatch):
    monkeypatch.setattr(credits, "AsyncSessionLocal", db)
    monkeypatch.setattr(settings, "CREDITS_GLOBAL_DAILY_SPEND_POINTS", 3)
    owners = [uuid.uuid4() for _ in range(6)]
    async with db() as s:
        s.add_all(User(id=o, username=o.hex, password_hash=uuid.uuid4().hex) for o in owners)
        await s.commit()

    async def reserve(owner):
        with billing_scope(owner, "test"):
            try:
                return await ModelCharge.begin("fake", [], 1000)
            except DailyModelBudgetExceeded:
                return None

    charges = await asyncio.gather(*(reserve(o) for o in owners))
    assert sum(c is not None for c in charges) == 3
    async with db() as s:
        assert await s.scalar(select(func.sum(CreditEntry.reserved_units)).where(CreditEntry.kind == "usage")) == 3000
    await next(c for c in charges if c).settle()
    assert await reserve(owners[0]) is not None
    assert credits.credit_actor.get() is None


@pytest.mark.asyncio
async def test_initial_gifts_cannot_exceed_global_ceiling(db, monkeypatch):
    monkeypatch.setattr(settings, "CREDITS_INITIAL_GLOBAL_DAILY_POINTS", 200)
    owners = [uuid.uuid4() for _ in range(5)]
    async with db() as s:
        s.add_all(User(id=o, username=o.hex, password_hash=uuid.uuid4().hex) for o in owners)
        await s.commit()

    async def gift(owner):
        try:
            async with db() as s:
                await credits.ensure_wallet(s, owner)
                await s.commit()
            return True
        except HTTPException as error:
            assert error.status_code == 429
            return False

    assert sum(await asyncio.gather(*(gift(o) for o in owners))) == 2
    async with db() as s:
        assert await s.scalar(select(func.sum(CreditEntry.delta_units))) == 200000


@pytest.mark.asyncio
async def test_registration_ip_daily_limit_ignores_spoofed_header(db, monkeypatch):
    from starlette.requests import Request
    monkeypatch.setattr(settings, "AUTH_REGISTRATIONS_PER_IP_DAY", 1)
    request = Request({"type": "http", "client": ("192.0.2.1", 1), "headers": []})
    await registration_limit(request)
    # Counting moved to post-commit: fill the quota table directly to simulate
    # a used-up daily allowance for the real client IP.
    import hashlib
    key = hashlib.sha256(b"192.0.2.1").hexdigest()
    await consume_limits([(f"registration-ip-day:{key}", 86400, settings.AUTH_REGISTRATIONS_PER_IP_DAY)])
    request.scope["headers"] = [(b"x-forwarded-for", b"192.0.2.2")]
    with pytest.raises(HTTPException) as error:
        await registration_limit(request)
    assert error.value.status_code == 429


@pytest.mark.parametrize("logger,template,args", [
    ("uvicorn.access", '%s - "%s %s HTTP/%s" %d', ("local", "GET", "/api/speech?ticket=SECRET&x=abc", "1.1", 200)),
    ("uvicorn.error", '%s - "WebSocket %s" [accepted]', ("local", "/live?ticket=SECRET")),
])
def test_uvicorn_http_and_websocket_queries_are_redacted(logger, template, args):
    record = logging.LogRecord(logger, logging.INFO, "", 1, template, args, None)
    CredentialLogFilter().filter(record)
    assert "SECRET" not in record.getMessage()
    assert "[redacted]" in record.getMessage()


def test_exception_traceback_keeps_type_but_redacts_query():
    from app.core.logging_setup import JsonFormatter
    try:
        raise ValueError("request /speech?ticket=SECRET")
    except ValueError:
        record = logging.LogRecord("uvicorn.error", logging.ERROR, "", 1, "request failed", (), sys.exc_info())
    CredentialLogFilter().filter(record)
    rendered = JsonFormatter().format(record)
    assert "SECRET" not in rendered and "ValueError" in rendered


@pytest.mark.asyncio
async def test_registration_gift_refusal_rolls_back_account(db, monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.api.auth_api import router
    from app.core.database import get_db

    async def session():
        async with db() as s:
            yield s

    monkeypatch.setattr(settings, "CREDITS_INITIAL_GLOBAL_DAILY_POINTS", 0)
    monkeypatch.setattr(settings, "CREDITS_INITIAL_POINTS", 100)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = session
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as client:
        response = await client.post("/auth/register", json={"username": "test_new_user", "password": uuid.uuid4().hex})
    assert response.status_code == 429
    async with db() as s:
        assert await s.scalar(select(func.count()).select_from(User)) == 0
        assert await s.scalar(select(func.count()).select_from(CreditWallet)) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal,code", [(InsufficientCredits, "insufficient_credits"),
                                         (DailyModelBudgetExceeded, "daily_budget")])
async def test_safe_refusals_never_exhaust_uncertain_recovery_budget(db, monkeypatch, refusal, code):
    store, owner, _, payload = await seed(db)
    counts = nodes(monkeypatch)
    original = workflow.match_agent

    async def refuse(*args, **kwargs):
        raise refusal()

    monkeypatch.setattr(workflow, "match_agent", refuse)
    identifier = uuid.uuid4()
    await store.enqueue(owner, identifier, "match", payload)
    for _ in range(settings.TASK_RECOVERY_MAX_ATTEMPTS + 2):
        await TaskRuntime(await store.claim_next(), store).execute()
        job = await store.load(owner, identifier)
        assert job["retry_required"] and job["failure_code"] == code
        async with db() as s:
            row = await s.get(MobileJob, (owner, identifier))
            assert row.recovery_failures == 0
        await store.retry(owner, identifier)
    monkeypatch.setattr(workflow, "match_agent", original)
    await TaskRuntime(await store.claim_next(), store).execute()
    assert (await store.load(owner, identifier))["status"] == "completed"
    assert counts == {"resume": 1, "jd": 1, "match": 1, "verify": 1}


@pytest.mark.asyncio
async def test_uncertain_recovery_budget_is_not_reset_by_safe_refusal(db, monkeypatch):
    store, owner, _, payload = await seed(db)
    nodes(monkeypatch)
    identifier = uuid.uuid4()
    await store.enqueue(owner, identifier, "match", payload)

    async def uncertain(*args, **kwargs):
        credits.credit_actor.get().summary.settled(uuid.uuid4(), "settled", 1)
        raise InsufficientCredits()

    async def safe(*args, **kwargs):
        raise InsufficientCredits()

    for index in range(settings.TASK_RECOVERY_MAX_ATTEMPTS):
        monkeypatch.setattr(workflow, "match_agent", uncertain)
        await TaskRuntime(await store.claim_next(), store).execute()
        job = await store.load(owner, identifier)
        assert job["failure_code"] == "uncertain"
        with pytest.raises(HTTPException):
            await store.retry(owner, identifier)
        if index == settings.TASK_RECOVERY_MAX_ATTEMPTS - 1:
            assert not job["retry_required"]
            with pytest.raises(HTTPException):
                await store.retry(owner, identifier, accept_repeat_cost=True)
            break
        await store.retry(owner, identifier, accept_repeat_cost=True)
        monkeypatch.setattr(workflow, "match_agent", safe)
        await TaskRuntime(await store.claim_next(), store).execute()
        async with db() as s:
            row = await s.get(MobileJob, (owner, identifier))
            assert row.recovery_failures == index + 1
        await store.retry(owner, identifier)


@pytest.mark.asyncio
async def test_recovery_counter_migration_is_additive_and_idempotent(db):
    from sqlalchemy import text

    from app.core.database import migrate_task_recovery

    store, owner, _, payload = await seed(db)
    identifier = uuid.uuid4()
    await store.enqueue(owner, identifier, "match", payload)
    async with db() as s:
        row = await s.get(MobileJob, (owner, identifier))
        row.status, row.failure_code = "failed", "insufficient_credits"
        row.attempt_count, row.retry_required = 5, False
        await s.commit()
    engine = db.kw["bind"]
    schema = engine.get_execution_options()["schema_translate_map"][None]
    assert schema.startswith("test_tts_") and schema.removeprefix("test_tts_").isalnum()
    async with engine.begin() as connection:
        await connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
        await connection.execute(text("ALTER TABLE mobile_jobs DROP COLUMN recovery_failures"))
        await migrate_task_recovery(connection)
        first = (await connection.execute(text("SELECT recovery_failures, retry_required FROM mobile_jobs"))).one()
        assert first == (4, True)  # Conservatively retain unclassified legacy history.
        await connection.execute(text("UPDATE mobile_jobs SET recovery_failures = 2"))
        await migrate_task_recovery(connection)
        assert (await connection.execute(text("SELECT recovery_failures FROM mobile_jobs"))).scalar_one() == 2


@pytest.mark.asyncio
async def test_wallet_info_uses_lock_free_read_when_no_expired_pending(db, monkeypatch):
    owner = uuid.uuid4()
    async with db() as s:
        s.add(User(id=owner, username=owner.hex[:20], password_hash=uuid.uuid4().hex))
        await s.commit()
    async with db() as s:
        # First call initializes the missing wallet via ensure_wallet.
        first = await credits.wallet_info(s, owner)
        assert first["balance"] == settings.CREDITS_INITIAL_POINTS

    async def forbidden(*args, **kwargs):
        pytest.fail("Read-only wallet_info should not lock/write when no expired pending entries exist")

    monkeypatch.setattr(credits, "ensure_wallet", forbidden)
    monkeypatch.setattr(credits, "release_expired", forbidden)
    async with db() as s:
        fast = await credits.wallet_info(s, owner)
        assert fast["available"] == settings.CREDITS_INITIAL_POINTS

    # When an expired pending entry exists, wallet_info falls back and releases it.
    monkeypatch.undo()
    async with db() as s:
        wallet = await s.get(CreditWallet, owner)
        wallet.reserved_units = 5000
        s.add(CreditEntry(
            user_id=owner, idempotency_key=f"expired:{uuid.uuid4()}", kind="usage",
            status="pending", delta_units=0, reserved_units=5000,
            expires_at=datetime.now(UTC) - timedelta(minutes=5),
        ))
        await s.commit()
    async with db() as s:
        released = await credits.wallet_info(s, owner)
        assert released["reserved"] == 0 and released["available"] == settings.CREDITS_INITIAL_POINTS
