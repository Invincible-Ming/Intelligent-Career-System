"""Read projection must not leak owners or restart/fence tasks while displaying them."""
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.api.executions_api import router
from app.core.database import get_db
from app.core.models import AgentRun, MobileJob, MockInterviewSession, ToolAttempt, ToolSession, User
from app.security.auth import operation_user
from app.services.executions import execution_detail, list_executions


async def seed(db):
    owner, other = uuid.uuid4(), uuid.uuid4()
    async with db() as session:
        session.add_all([User(id=x, username=x.hex[:16], password_hash=uuid.uuid4().hex) for x in (owner, other)])
        await session.commit()
    return owner, other


def run(owner, **kwargs):
    return AgentRun(id=uuid.uuid4(), owner_id=owner, task_type="match", status="running", input_data={}, **kwargs)


def job(owner, run_id=None, **kwargs):
    return MobileJob(owner_id=owner, client_request_id=uuid.uuid4(), request_signature="test",
                     kind="match", run_id=str(run_id) if run_id else None, **kwargs)


@pytest.mark.asyncio
async def test_owner_scope_alias_dedup_tools_and_safe_serialization(db):
    owner, other = await seed(db)
    a, b = run(owner), run(other)
    a.input_data = {"jd_text": "PRIVATE_INPUT_NEVER_RETURNED", "match_run_id": str(b.id)}
    a.result_data = {"total_score": 82}
    a.status = "completed"
    j = job(owner, a.id, status="completed")
    own_tool, foreign_tool = uuid.uuid4(), uuid.uuid4()
    async with db() as s:
        s.add_all([a, b, j])
        s.add_all([ToolSession(id=x, owner_id=u, scope_type="match", scope_id=a.id, max_attempts=4,
                              max_web_attempts=2, deadline=datetime.now(UTC) + timedelta(minutes=5))
                   for x, u in ((own_tool, owner), (foreign_tool, other))])
        await s.flush()
        s.add_all([ToolAttempt(session_id=x, tool="search_web", provider="search", args_hash="SECRET_ARGS_HASH",
                               status="completed", duration_ms=120, result_count=3)
                   for x in (own_tool, foreign_tool)])
        await s.commit()
        page = await list_executions(s, owner)
        assert [x["execution_id"] for x in page["items"]] == [f"run:{a.id}"]
        detail = await execution_detail(s, owner, f"job:{j.client_request_id}")
        assert detail["execution_id"] == f"run:{a.id}"
        assert detail["requested_execution_id"] == f"job:{j.client_request_id}"
        assert len(detail["tools"]) == 1
        assert detail["related"] == []
        assert detail["result"]["total_score"] == 82
        assert "PRIVATE_INPUT_NEVER_RETURNED" not in str(detail)
        assert "SECRET_ARGS_HASH" not in str(detail)
        assert "lease_token" not in str(detail)
        for identifier in (f"run:{b.id}", f"practice:{uuid.uuid4()}", "bad", f"job:{uuid.uuid4()}"):
            with pytest.raises(Exception) as exc:
                await execution_detail(s, owner, identifier)
            assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_expired_delivery_is_interrupted_without_mutation_or_replay(db):
    owner, other = await seed(db)
    a = run(owner)
    expired = datetime.now(UTC) - timedelta(minutes=2)
    linked = job(owner, a.id, status="running", lease_token=uuid.uuid4(), lease_until=expired)
    orphan = job(owner, uuid.uuid4(), status="queued", lease_token=uuid.uuid4(), lease_until=expired)
    # Even a forged foreign run reference must neither reveal nor hide this job.
    b = run(other)
    orphan.run_id = str(b.id)
    async with db() as s:
        s.add_all([a, b, linked, orphan])
        await s.commit()
        page = await list_executions(s, owner)
        assert len(page["items"]) == 2
        assert {x["status"] for x in page["items"]} == {"interrupted"}
        detail = await execution_detail(s, owner, f"run:{a.id}")
        assert detail["status"] == "interrupted"
        assert not detail["attempts"][0]["lease_active"]
        assert "中断" in detail["stage"]
        orphan_detail = await execution_detail(s, owner, f"job:{orphan.client_request_id}")
        assert orphan_detail["execution_id"].startswith("job:")
        assert orphan_detail["result"] is None
        # A read cannot ACK, fail, renew or restart the actual job.
        await s.refresh(linked)
        await s.refresh(a)
        assert linked.status == "running" and linked.lease_until == expired
        assert a.status == "running"


@pytest.mark.asyncio
async def test_completed_result_and_latest_resume_outrank_old_failures(db):
    owner, _ = await seed(db)
    now = datetime.now(UTC)
    a = run(owner)
    a.status = "paused"
    old = job(owner, a.id, status="failed", created_at=now - timedelta(minutes=1))
    latest = job(owner, a.id, status="running", created_at=now, lease_token=uuid.uuid4(),
                 lease_until=now + timedelta(minutes=1))
    latest.kind = "resume"
    async with db() as s:
        s.add_all([a, old, latest])
        await s.commit()
        detail = await execution_detail(s, owner, f"run:{a.id}")
        assert detail["status"] == "running"
        assert detail["attempts"][0]["kind"] == "resume"
        a.status = "completed"
        latest.status = "failed"
        await s.commit()
        detail = await execution_detail(s, owner, f"run:{a.id}")
        assert detail["status"] == "completed"


@pytest.mark.asyncio
async def test_sql_pagination_filter_and_practice_parent(db):
    owner, _ = await seed(db)
    parent = run(owner)
    parent.task_type = "interview"
    practice = MockInterviewSession(id=uuid.uuid4(), owner_id=owner, title="示例公司 · 开发实习生",
        source_plan_id=parent.id, questions=[{"question": "q"}] * 5, turns=[{"answer": "private answer"}], status="ended")
    async with db() as s:
        s.add_all([parent, *[run(owner) for _ in range(24)]])
        await s.flush()
        s.add(practice)
        await s.commit()
        first = await list_executions(s, owner, limit=20)
        second = await list_executions(s, owner, offset=20, limit=20)
        assert first["has_more"] and len(first["items"]) == 20
        assert not second["has_more"] and len(second["items"]) == 6
        assert len({x["execution_id"] for x in first["items"] + second["items"]}) == 26
        only = await list_executions(s, owner, kind="practice")
        assert len(only["items"]) == 1 and only["items"][0]["status"] == "ended"
        assert "private answer" not in str(only)
        detail = await execution_detail(s, owner, f"practice:{practice.id}")
        assert detail["progress"] == {"done": 1, "total": 5}
        assert detail["related"][0]["execution_id"] == f"run:{parent.id}"


@pytest.mark.asyncio
async def test_api_authentication_and_parameter_validation(db):
    owner, _ = await seed(db)
    app = FastAPI()
    app.include_router(router, prefix="/api")
    async def database():
        async with db() as s:
            yield s
    app.dependency_overrides[get_db] = database
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as client:
        assert (await client.get("/api/executions")).status_code == 401
        async with db() as s:
            user = await s.scalar(select(User).where(User.id == owner))
        app.dependency_overrides[operation_user] = lambda: user
        assert (await client.get("/api/executions?limit=51")).status_code == 422
        assert (await client.get("/api/executions?kind=anything")).status_code == 422
        assert (await client.get("/api/executions?offset=-1")).status_code == 422
        assert (await client.get("/api/executions")).json()["items"] == []
        assert (await client.get("/api/executions/run:invalid")).status_code == 404
