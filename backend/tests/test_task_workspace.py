"""Real isolated PostgreSQL; deterministic workspace processing, no paid calls."""
import asyncio
import base64
import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import delete, func, select

from app.api.executions_api import router
from app.core.database import get_db
from app.core.models import AgentRun, TaskCheckpoint, TaskWorkspace, User, WorkspaceFile
from app.security.auth import operation_user
from app.services.mobile_job_store import MobileLeaseLost
from app.services.task_workspace import WorkspaceStore, invalidate_workspace, queue_workspace, workspace_view
from app.services.workspace_protocol import MAX_FILE_BYTES, decode_files, render_report, verify_export


def payload():
    return {'version': 1, 'manifest': {'run_id': str(uuid.uuid4()), 'generation': 1,
        'task_type': 'match', 'status': 'completed', 'source_refs': {}},
        'report': {'total_score': 82, 'suggestions': ['补充真实评测依据']}, 'memory': {'goal': '评估匹配程度'}}


@pytest.mark.parametrize('path', ['../.env', '/etc/passwd', 'reports/../../secret', 'reports/x.py', 'task/memory.json\x00'])
def test_fixed_paths_reject_traversal_and_executable_artifacts(path):
    files = render_report(payload())
    files[0]['path'] = path
    with pytest.raises(ValueError):
        decode_files(files)


def test_checksums_quotas_and_snapshot_identity_are_independently_checked():
    request = payload()
    files = render_report(request)
    assert {f['path'] for f in verify_export(request, files)} == {
        'reports/report.json', 'reports/report.md', 'task/memory.json', 'task/manifest.json'}
    files[0]['sha256'] = '0' * 64
    with pytest.raises(ValueError):
        decode_files(files)
    with pytest.raises(ValueError):
        render_report({**request, 'report': {'text': 'a' * MAX_FILE_BYTES}})
    files = render_report(request)
    files.append(files[0])
    with pytest.raises(ValueError):
        decode_files(files)
    files = render_report(request)
    data = b'{"total_score":100}'
    files[0].update(data=base64.b64encode(data).decode(), sha256=hashlib.sha256(data).hexdigest())
    with pytest.raises(ValueError, match='snapshot mismatch'):
        verify_export(request, files)


@pytest.mark.parametrize('changes', [{'version': 2}, {'command': 'cat /etc/passwd'},
    {'manifest': {'task_type': 'shell', 'status': 'completed'}}, {'report': []}])
def test_unknown_commands_and_shapes_cannot_become_execution(changes):
    with pytest.raises(ValueError):
        render_report({**payload(), **changes})


async def seed(db):
    owner, other, run_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with db() as s:
        s.add_all([User(id=u, username=u.hex[:16], password_hash=uuid.uuid4().hex) for u in (owner, other)])
        await s.flush()
        s.add(AgentRun(id=run_id, owner_id=owner, task_type='match', status='completed',
            input_data={'resume_document_id': str(uuid.uuid4())}, result_data={'total_score': 82}))
        await s.flush()
        s.add(TaskCheckpoint(run_id=run_id, owner_id=owner, initial_state={}, state={}, memory={'goal': '测试任务目标'}))
        await s.commit()
    return WorkspaceStore(db), owner, other, run_id


@pytest.mark.asyncio
async def test_idempotency_concurrent_claims_durable_files_and_cascade(db):
    store, owner, _, run_id = await seed(db)
    one = await store.enqueue(owner, run_id)
    again = await store.enqueue(owner, run_id)
    assert one['generation'] == again['generation'] == 1
    claims = await asyncio.gather(store.claim_next(), store.claim_next())
    assert sum(c is not None for c in claims) == 1
    claim = next(c for c in claims if c)
    await store.publish(claim, render_report(claim['payload']))
    async with db() as session:
        view = await workspace_view(session, owner, run_id)
        assert view['status'] == 'ready' and len(view['files']) == 4
        assert 'data' not in view['files'][0]  # Listing never loads bodies.
        assert 'token' not in str(view)
    assert (await store.enqueue(owner, run_id))['generation'] == 1
    assert await WorkspaceStore(db).claim_next() is None  # Restart does not replay ready export.
    async with db() as session:
        await session.execute(delete(AgentRun).where(AgentRun.id == run_id))
        await session.commit()
        assert await session.scalar(select(func.count()).select_from(WorkspaceFile)) == 0
        assert await session.get(TaskWorkspace, run_id) is None


@pytest.mark.asyncio
async def test_expired_lease_and_new_generation_fence_late_writers(db):
    store, owner, _, run_id = await seed(db)
    await store.enqueue(owner, run_id)
    old = await store.claim_next()
    async with db() as session:
        row = await session.get(TaskWorkspace, run_id)
        row.lease_until = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    new = await store.claim_next()
    assert new['token'] != old['token']
    with pytest.raises(MobileLeaseLost):
        await store.publish(old, render_report(old['payload']))
    await store.publish(new, render_report(new['payload']))
    async with db() as session:
        run = await session.get(AgentRun, run_id)
        await invalidate_workspace(session, run)
        run.result_data = {'total_score': 95}
        await queue_workspace(session, run)
        await session.commit()
        current = await workspace_view(session, owner, run_id)
        assert current['generation'] > current['ready_generation']
        assert len(current['files']) == 4  # Old files survive a failed refresh.
    claim = await store.claim_next()
    await store.failed(claim)
    with pytest.raises(MobileLeaseLost):
        await store.publish(claim, render_report(claim['payload']))
    async with db() as session:
        row = await session.get(TaskWorkspace, run_id)
        row.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    latest = await store.claim_next()
    await store.publish(latest, render_report(latest['payload']))
    async with db() as session:
        assert await session.scalar(select(func.count()).select_from(WorkspaceFile)) == 4
        row = await session.scalar(select(WorkspaceFile).where(WorkspaceFile.path == 'reports/report.json'))
        assert json.loads(row.data)['total_score'] == 95


@pytest.mark.asyncio
async def test_api_owner_check_download_headers_and_no_public_paths(db, monkeypatch):
    store, owner, other, run_id = await seed(db)
    await store.enqueue(owner, run_id)
    claim = await store.claim_next()
    await store.publish(claim, render_report(claim['payload']))
    monkeypatch.setattr('app.api.executions_api.workspace_store', store)
    app = FastAPI()
    app.include_router(router, prefix='/api')
    async def database():
        async with db() as s:
            yield s
    app.dependency_overrides[get_db] = database
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        assert (await client.get(f'/api/executions/run:{run_id}')).status_code == 401
        async with db() as session:
            user = await session.get(User, owner)
            foreign = await session.get(User, other)
        app.dependency_overrides[operation_user] = lambda: user
        detail = (await client.get(f'/api/executions/run:{run_id}')).json()
        workspace = (await client.get(f'/api/executions/run:{run_id}/workspace')).json()
        assert workspace == detail['workspace']
        item = detail['workspace']['files'][0]
        url = f"/api/executions/run:{run_id}/workspace/files/{item['id']}"
        response = await client.get(url)
        assert response.status_code == 200 and response.content
        assert response.headers['Content-Disposition'].startswith('attachment;')
        assert response.headers['X-Content-Type-Options'] == 'nosniff'
        assert response.headers['Cache-Control'] == 'no-store'
        app.dependency_overrides[operation_user] = lambda: foreign
        assert (await client.get(f'/api/executions/run:{run_id}/workspace')).status_code == 404
        assert (await client.get(url)).status_code == 404
        assert (await client.post(f'/api/executions/run:{run_id}/workspace')).status_code == 404
        with pytest.raises(HTTPException):
            await store.enqueue(other, run_id)


@pytest.mark.asyncio
async def test_legacy_report_update_is_marked_stale_and_reexported(db):
    store, owner, _, run_id = await seed(db)
    await store.enqueue(owner, run_id)
    claim = await store.claim_next()
    await store.publish(claim, render_report(claim['payload']))
    async with db() as session:
        run = await session.get(AgentRun, run_id)
        run.result_data = {'total_score': 70}
        await session.commit()
        assert (await workspace_view(session, owner, run_id))['status'] == 'stale'
    updated = await store.enqueue(owner, run_id)
    assert updated['generation'] == 2
    claim = await store.claim_next()
    assert claim['payload']['report']['total_score'] == 70
    await store.publish(claim, render_report(claim['payload']))


@pytest.mark.asyncio
async def test_worker_completion_queues_export_and_export_failure_never_replays_models(db, monkeypatch):
    from test_task_worker import nodes
    from test_task_worker import seed as seed_task

    from app.services.task_runtime import TaskRuntime
    from app.services.workspace_runtime import export_workspace
    store, owner, _, inputs = await seed_task(db)
    calls = nodes(monkeypatch)
    identifier = uuid.uuid4()
    submitted = await store.enqueue(owner, identifier, 'match', inputs)
    await TaskRuntime(await store.claim_next(), store).execute()
    assert (await store.load(owner, identifier))['status'] == 'completed'
    workspace = WorkspaceStore(db)
    claim = await workspace.claim_next()
    assert str(claim['run_id']) == submitted['run_id']
    before = dict(calls)
    async def unavailable(_):
        raise ConnectionError
    monkeypatch.setattr('app.services.workspace_runtime.render_workspace', unavailable)
    await export_workspace(claim, workspace)
    async with db() as session:
        row = await session.get(TaskWorkspace, claim['run_id'])
        row.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    async def render(claim):
        return render_report(claim['payload'])
    monkeypatch.setattr('app.services.workspace_runtime.render_workspace', render)
    await export_workspace(await workspace.claim_next(), workspace)
    assert dict(calls) == before
    assert (await store.load(owner, identifier))['status'] == 'completed'


@pytest.mark.asyncio
async def test_export_retries_are_bounded_and_pending_state_survives_worker_restart(db):
    store, owner, _, run_id = await seed(db)
    await store.enqueue(owner, run_id)
    for _ in range(3):
        claim = await WorkspaceStore(db).claim_next()
        assert claim
        await store.failed(claim)
        async with db() as session:
            row = await session.get(TaskWorkspace, run_id)
            row.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()
    assert await store.claim_next() is None
    async with db() as session:
        assert (await workspace_view(session, owner, run_id))['status'] == 'failed'
        assert (await session.get(AgentRun, run_id)).status == 'completed'
