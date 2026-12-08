"""Read projection must not leak owners or restart/fence tasks while displaying them."""
import asyncio
import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select, update

from app.api.executions_api import router
from app.core.database import get_db
from app.core.models import AgentRun, MobileJob, MockInterviewSession, SkillDraft, ToolAttempt, ToolSession, User
from app.security.auth import operation_user
from app.services import task_events
from app.services.conversation_service import conversation_service
from app.services.executions import execution_detail, execution_status, list_executions


async def seed(db):
    owner, other = uuid.uuid4(), uuid.uuid4()
    async with db() as session:
        session.add_all([User(id=x, username=x.hex[:16], password_hash=uuid.uuid4().hex) for x in (owner, other)])
        await session.commit()
    return owner, other


@pytest.mark.asyncio
async def test_skill_replay_endpoint_is_owned_and_keeps_original_result(db):
    owner, other = await seed(db)
    receipt = {'status': 'needs_revision', 'skill_id': 'learning-sprint-coach'}
    draft = '## 本周任务清单\n先做一轮回归测试。'
    async with db() as session:
        conversation = await conversation_service.create_conversation(session=session, owner_id=owner)
        message = await conversation_service.add_message(
            session=session, owner_id=owner, conversation_id=conversation.id, role='assistant',
            content='当时保存的交付结果', metadata={'skill_acceptance': receipt}, skill_draft=draft,
        )
        old_message = await conversation_service.add_message(
            session=session, owner_id=owner, conversation_id=conversation.id, role='assistant',
            content='没有初稿的旧记录', metadata={'skill_acceptance': receipt},
        )

    async def database():
        async with db() as session:
            yield session

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = database
    app.dependency_overrides[operation_user] = lambda: SimpleNamespace(id=owner)
    url = f'/executions/skill:{message.id}'
    async with AsyncClient(transport=ASGITransport(app), base_url='http://test') as client:
        detail = (await client.get(url)).json()
        assert detail['has_skill_draft'] is True and draft not in str(detail)
        assert draft not in (await client.get(url + '/status')).text
        response = await client.get(url + '/skill-draft')
        assert response.headers['cache-control'] == 'no-store'
        replay = response.json()
        assert replay['draft'] == draft
        assert replay['aligned_draft'] == draft.replace('本周任务清单', '本周期任务清单')
        assert replay['status'] == 'needs_revision'
        assert '自测与验收标准' in replay['missing_sections']
        assert (await client.get(url)).json()['skill_acceptance'] == receipt
        assert (await client.get(f'/executions/skill:{old_message.id}/skill-draft')).status_code == 404
        app.dependency_overrides[operation_user] = lambda: SimpleNamespace(id=other)
        assert (await client.get(url + '/skill-draft')).status_code == 404

    async with db() as session:
        assert await conversation_service.delete_conversation(
            session=session, owner_id=owner, conversation_id=conversation.id,
        )
        assert await session.get(SkillDraft, message.id) is None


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
        assert (await execution_status(s, owner, f"job:{j.client_request_id}"))["execution_id"] == f"run:{a.id}"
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
        assert (await execution_status(s, owner, f"practice:{practice.id}"))["progress"] == detail["progress"]


@pytest.mark.asyncio
async def test_list_response_size_is_independent_of_saved_history_and_keeps_pause(db):
    owner, _ = await seed(db)
    now = datetime(2026, 12, 7, 2, 0, tzinfo=UTC)
    small_run = run(owner, created_at=now)
    large_run = run(owner, created_at=now + timedelta(seconds=1))
    line = "synthetic execution event\n"
    short_history = line * 3
    large_history = (line * (1_000_000 // len(line) + 1))[:1_000_000]
    async with db() as session:
        user = await session.get(User, owner)
        engine = session.bind.sync_engine
        for row in (small_run, large_run):
            row.status = "paused"
            row.updated_at = now
            # Store synthetic text in the detail-only result payload.
            row.result_data = {"job_title": "离线测试岗位", "synthetic_history": short_history}
        # A delivery can finish successfully while the business task awaits review.
        session.add_all([small_run, large_run, job(owner, large_run.id, status="completed")])
        await session.commit()

    app = FastAPI()
    app.include_router(router, prefix="/api")

    async def database():
        async with db() as session:
            yield session

    app.dependency_overrides[get_db] = database
    app.dependency_overrides[operation_user] = lambda: user
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as client:
        queries = []

        def capture(_connection, _cursor, statement, *_):
            queries.append(statement)

        baseline = await client.get("/api/executions")
        assert baseline.status_code == 200
        assert [item["status"] for item in baseline.json()["items"]] == ["paused", "paused"]
        assert "synthetic_history" not in baseline.text
        status_path = f"/api/executions/run:{large_run.id}/status"
        status_before = await client.get(status_path)
        async with db() as session:
            await session.execute(update(AgentRun).where(AgentRun.id == large_run.id).values(
                result_data={"job_title": "离线测试岗位", "synthetic_history": large_history}, updated_at=now))
            await session.commit()

        event.listen(engine, "before_cursor_execute", capture)
        try:
            for _ in range(3):
                repeated = await client.get("/api/executions")
                assert repeated.status_code == 200 and repeated.content == baseline.content
                current_status = await client.get(status_path)
                assert current_status.status_code == 200 and current_status.content == status_before.content
        finally:
            event.remove(engine, "before_cursor_execute", capture)
        assert queries and not any(re.search(
            r"\b(?:agent_runs\.(?:input_data|result_data)|mobile_jobs\.(?:payload|result))(?=\s*(?:,|FROM\b))",
            query, re.IGNORECASE,
        ) for query in queries)
        assert not any("execution_spans" in query or "task_checkpoints" in query for query in queries)
        assert current_status.json()["status"] == "paused"
        assert current_status.json()["requires_confirmation"]
        assert current_status.json()["latest_attempt"]["status"] == "completed"
        assert "synthetic_history" not in current_status.text
        detail_sizes = []
        for row, expected in ((small_run, short_history), (large_run, large_history)):
            response = await client.get(f"/api/executions/run:{row.id}")
            assert response.status_code == 200
            result = response.json()
            assert result["status"] == "paused" and result["stage"] == "等待你确认后继续"
            assert result["result"]["synthetic_history"] == expected
            if row is large_run:
                assert result["attempts"][0]["status"] == "completed"
            detail_sizes.append(len(response.content))
        async with db() as session:
            await session.execute(update(AgentRun).where(AgentRun.id == large_run.id).values(status="completed"))
            await session.commit()
        finished = (await client.get(status_path)).json()
        assert finished["status"] == "completed" and not finished["requires_confirmation"] and "result" not in finished
        saved = (await client.get(f"/api/executions/run:{large_run.id}")).json()
        assert saved["result"]["synthetic_history"] == large_history
        print(f"history={len(short_history)}/{len(large_history)} B; "
              f"list_both={len(baseline.content)} B; status={len(current_status.content)} B; detail={detail_sizes} B")


@pytest.mark.asyncio
async def test_execution_sse_pushes_owned_light_status_and_stops_for_review(db, monkeypatch):
    owner, other = await seed(db)
    candidate = run(owner)
    delivery = job(owner, candidate.id, status="running", lease_token=uuid.uuid4(),
                   lease_until=datetime.now(UTC) + timedelta(minutes=2))
    async with db() as session:
        session.add_all([candidate, delivery])
        user, foreign = [await session.get(User, uid) for uid in (owner, other)]
        await session.commit()

    queue = asyncio.Queue()
    waiting = asyncio.Event()
    subscribed = []
    published = []
    closed = []

    async def subscribe(*channels):
        subscribed.extend(channels)

    async def message(**options):
        timeout = options["timeout"]
        if timeout:
            waiting.set()
            return await asyncio.wait_for(queue.get(), timeout)
        return queue.get_nowait() if not queue.empty() else None

    async def publish(channel, data):
        published.append((channel, data))
        if channel in subscribed:
            queue.put_nowait({"type": "message", "data": data})

    async def close(**_):
        closed.append(True)

    pubsub = SimpleNamespace(subscribe=subscribe, get_message=message, aclose=close)
    monkeypatch.setattr(task_events, "get_redis", lambda: SimpleNamespace(
        pubsub=lambda **_: pubsub, publish=publish, aclose=close))
    app = FastAPI()
    app.include_router(router, prefix="/api")
    path = f"/api/executions/run:{candidate.id}/events"
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as client:
        app.dependency_overrides[operation_user] = lambda: foreign
        assert (await client.get(path)).status_code == 404
        assert subscribed == []
        app.dependency_overrides[operation_user] = lambda: user
        stream = asyncio.create_task(client.get(path))
        try:
            await asyncio.wait_for(waiting.wait(), 3)
            async with db() as session:
                await session.execute(update(AgentRun).where(AgentRun.id == candidate.id).values(
                    status="paused", result_data={"synthetic_history": "x" * 1_000_000}))
                await session.execute(update(MobileJob).where(
                    MobileJob.client_request_id == delivery.client_request_id).values(status="completed"))
                await session.commit()
            await task_events.publish_job_event(owner, delivery.client_request_id, {
                "run_id": str(candidate.id), "result": {"synthetic_history": "x" * 1_000_000},
            })
            response = await asyncio.wait_for(stream, 3)
        finally:
            if not stream.done():
                stream.cancel()
                await asyncio.gather(stream, return_exceptions=True)

    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-accel-buffering"] == "no"
    frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert [frame["status"] for frame in frames] == ["running", "paused"]
    assert frames[-1]["requires_confirmation"] and frames[-1]["latest_attempt"]["status"] == "completed"
    assert len(response.content) < 2000 and "synthetic_history" not in response.text
    assert subscribed == [task_events.execution_channel(owner, f"run:{candidate.id}")]
    assert sorted(published) == sorted([(subscribed[0], "changed"),
                                       (task_events.job_channel(owner, delivery.client_request_id), "changed")])
    assert closed == [True, True]
    print(f"execution SSE running + paused frames={len(response.content)} B")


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
        assert (await client.get(f"/api/executions/run:{uuid.uuid4()}/status")).status_code == 404
        assert (await client.get(f"/api/executions/run:{uuid.uuid4()}/workspace")).status_code == 404
