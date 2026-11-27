"""Real PostgreSQL admission across simulated independent Worker instances."""
import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from test_task_worker import seed

from app.core.config import settings
from app.core.models import Document, DocumentJob, MobileJob, OperationLease, User
from app.services import document_jobs as module
from app.services.document_jobs import DocumentJobs


@pytest.mark.asyncio
async def test_long_task_per_user_queue_and_global_queue_are_atomic(db, monkeypatch):
    store, owner, _, payload = await seed(db)
    monkeypatch.setattr(settings, "TASK_MAX_OUTSTANDING_PER_USER", 2)
    monkeypatch.setattr(settings, "TASK_MAX_OUTSTANDING", 2)

    async def enqueue():
        try:
            return await store.enqueue(owner, uuid.uuid4(), "match", payload)
        except HTTPException as e:
            assert e.status_code == 429 and e.headers["Retry-After"]
            return None

    results = await asyncio.gather(*(enqueue() for _ in range(8)))
    assert sum(item is not None for item in results) == 2
    existing = next(item for item in results if item)
    again = await store.enqueue(owner, uuid.UUID(existing["job_id"]), "match", payload)
    assert again["run_id"] == existing["run_id"]  # A duplicate uses no queue capacity.


@pytest.mark.asyncio
async def test_saturated_owner_cannot_hide_eligible_jobs_after_candidate_page(db, monkeypatch):
    store, owner, _, payload = await seed(db)
    other_store, other, _, other_payload = await seed(db)
    monkeypatch.setattr(settings, "TASK_MAX_OUTSTANDING_PER_USER", 64)
    for _ in range(33):
        await store.enqueue(owner, uuid.uuid4(), "match", payload)
    last = await other_store.enqueue(other, uuid.uuid4(), "match", other_payload)
    async with db() as s:
        s.add_all(OperationLease(owner_id=owner, expires_at=datetime.now(UTC) + timedelta(minutes=1))
                  for _ in range(settings.MAX_CONCURRENT_OPERATIONS))
        await s.commit()
    claim = await store.claim_next()
    assert claim["owner"] == other and str(claim["identifier"]) == last["job_id"]


@pytest.mark.asyncio
async def test_many_workers_cannot_exceed_global_long_task_slots(db, monkeypatch):
    store, owner, _, payload = await seed(db)
    monkeypatch.setattr(settings, "MOBILE_JOB_MAX_WORKERS", 2)
    monkeypatch.setattr(settings, "MAX_CONCURRENT_OPERATIONS", 8)
    for _ in range(6):
        await store.enqueue(owner, uuid.uuid4(), "match", payload)
    claims = await asyncio.gather(*(store.claim_next() for _ in range(8)))
    assert sum(c is not None for c in claims) == 2
    async with db() as s:
        assert await s.scalar(select(func.count()).select_from(MobileJob).where(MobileJob.status == "running")) == 2


async def documents(db, owners, kinds):
    identifiers = [uuid.uuid4() for _ in kinds]
    async with db() as s:
        for owner in set(owners):
            s.add(User(id=owner, username=owner.hex, password_hash=uuid.uuid4().hex))
        await s.flush()
        for identifier, owner in zip(identifiers, owners, strict=True):
            s.add(Document(id=identifier, owner_id=owner, filename="capacity.md", document_type="knowledge",
                           status="processing", minio_object_key=identifier.hex))
        await s.flush()
        for identifier, kind in zip(identifiers, kinds, strict=True):
            s.add(DocumentJob(document_id=identifier, kind=kind, generation=1, status="pending", attempts=0,
                              next_attempt_at=datetime.now(UTC) - timedelta(seconds=1)))
        await s.commit()
    return identifiers


@pytest.mark.asyncio
async def test_document_global_slots_do_not_multiply_with_workers(db, monkeypatch):
    monkeypatch.setattr(module, "AsyncSessionLocal", db)
    monkeypatch.setattr(settings, "DOCUMENT_PARSE_MAX_ACTIVE", 2)
    ids = await documents(db, [uuid.uuid4() for _ in range(8)], ["parse"] * 8)
    tokens = await asyncio.gather(*(DocumentJobs().claim(i, "parse", 1) for i in ids))
    assert sum(t is not None for t in tokens) == 2
    async with db() as s:
        rows = (await s.scalars(select(DocumentJob))).all()
        assert sum(row.status == "running" for row in rows) == 2
        assert all(row.attempts == 0 and row.lease_token is None for row in rows if row.status == "pending")


@pytest.mark.asyncio
async def test_document_owner_slots_are_shared_by_parse_and_index(db, monkeypatch):
    monkeypatch.setattr(module, "AsyncSessionLocal", db)
    monkeypatch.setattr(settings, "DOCUMENT_MAX_ACTIVE_PER_USER", 2)
    kinds = ["parse", "parse", "index", "index"]
    ids = await documents(db, [uuid.uuid4()] * 4, kinds)
    tokens = await asyncio.gather(*(DocumentJobs().claim(i, k, 1) for i, k in zip(ids, kinds, strict=True)))
    assert sum(t is not None for t in tokens) == 2
    # Finishing one job makes capacity available without waiting for its lease expiry.
    index = next(n for n, token in enumerate(tokens) if token)
    jobs = DocumentJobs()
    async with db() as s:
        await jobs.complete_in_transaction(s, ids[index], kinds[index], 1, tokens[index])
        for row in (await s.scalars(select(DocumentJob).where(DocumentJob.status == "pending"))).all():
            row.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
        await s.commit()
    deferred = next(n for n, token in enumerate(tokens) if token is None)
    assert await jobs.claim(ids[deferred], kinds[deferred], 1) is not None


@pytest.mark.asyncio
async def test_document_capacity_deferral_is_committed_before_ack_and_republished(db, monkeypatch):
    monkeypatch.setattr(module, "AsyncSessionLocal", db)
    monkeypatch.setattr(settings, "DOCUMENT_PARSE_MAX_ACTIVE", 1)
    ids = await documents(db, [uuid.uuid4(), uuid.uuid4()], ["parse", "parse"])
    jobs = DocumentJobs()
    assert await jobs.claim(ids[0], "parse", 1)
    acked = []

    async def ack():
        async with db() as s:
            job = await s.get(DocumentJob, (ids[1], "parse"))
            assert job.status == "pending" and job.attempts == 0
        acked.append(True)

    async def forbidden(*_, **kwargs):
        pytest.fail("Capacity deferral must not execute or NACK into a tight loop")

    monkeypatch.setattr(jobs, "execute", forbidden)
    message = SimpleNamespace(body=json.dumps({"document_id": str(ids[1]), "kind": "parse", "generation": 1}).encode(),
                              ack=ack, nack=forbidden, reject=forbidden)
    await jobs.consume(message, expected_kind="parse")
    assert acked == [True]
    async with db() as s:
        row = await s.get(DocumentJob, (ids[1], "parse"))
        row.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
        await s.commit()
    published = []

    async def publish(payload):
        published.append(payload)

    monkeypatch.setattr(jobs.broker, "publish", publish)
    assert await jobs.dispatch_once() == 1
    assert published[0]["document_id"] == str(ids[1])


@pytest.mark.asyncio
async def test_container_capacity_refusal_does_not_burn_document_attempts(db, monkeypatch):
    from app.services.sandbox_client import SandboxBusy
    monkeypatch.setattr(module, "AsyncSessionLocal", db)
    ids = await documents(db, [uuid.uuid4()], ["parse"])
    jobs = DocumentJobs()
    token = await jobs.claim(ids[0], "parse", 1)
    await jobs.finish(ids[0], "parse", 1, token, SandboxBusy("busy"))
    async with db() as s:
        row = await s.get(DocumentJob, (ids[0], "parse"))
        doc = await s.get(Document, ids[0])
        assert row.status == "pending" and row.attempts == 0 and row.lease_token is None
        assert doc.status == "processing" and doc.processing_stage == "queued"
