"""Owned, generation-fenced workspace exports. No filesystem paths from clients.

Small artifacts are stored transactionally in PostgreSQL. Only the current
published generation is retained; a failed refresh preserves previous files.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert

from app.core.config import settings
from app.core.models import AgentRun, TaskCheckpoint, TaskWorkspace, User, WorkspaceFile
from app.services.mobile_job_store import MobileJobStore, MobileLeaseLost
from app.services.task_events import publish_execution_event, publish_worker_wakeup
from app.services.workspace_protocol import (
    MAX_FILE_BYTES,
    MAX_RICH_TOTAL_BYTES,
    MAX_TOTAL_BYTES,
    TITLES,
    VERSION_RICH,
    verify_export,
)

LEASE_SECONDS = 60
MAX_ATTEMPTS = 3


def report_fingerprint(run):
    return hashlib.sha256(json.dumps([run.task_type, run.status, run.result_data],
        sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


async def queue_workspace(session, run, *, bundle: str = 'core'):
    """Called inside the same fenced transaction that saves the report."""
    if not settings.TASK_WORKSPACE_ENABLED:
        return
    bundle_name = 'rich' if bundle == 'rich' else 'core'
    await session.execute(insert(TaskWorkspace).values(run_id=run.id, owner_id=run.owner_id,
        status='queued', bundle=bundle_name, generation=1, attempts=0, source_hash=report_fingerprint(run)).on_conflict_do_update(
            index_elements=['run_id'], set_={
            'status': 'queued', 'bundle': bundle_name, 'generation': TaskWorkspace.generation + 1, 'attempts': 0,
            'source_hash': report_fingerprint(run),
            'lease_token': None, 'lease_until': None, 'error': None, 'next_attempt_at': func.clock_timestamp(),
            'updated_at': func.clock_timestamp()}))


async def invalidate_workspace(session, run):
    row = await session.scalar(select(TaskWorkspace).where(TaskWorkspace.run_id == run.id,
        TaskWorkspace.owner_id == run.owner_id).with_for_update())
    if row:
        row.generation += 1
        row.status, row.lease_token, row.lease_until = 'stale', None, None


async def workspace_view(session, owner, run_id, *, run=None):
    row = await session.scalar(select(TaskWorkspace).where(TaskWorkspace.owner_id == owner,
        TaskWorkspace.run_id == run_id).execution_options(populate_existing=True))
    if row is None:
        return {'status': 'not_created', 'files': [], 'enabled': settings.TASK_WORKSPACE_ENABLED}
    files = (await session.execute(select(WorkspaceFile.id, WorkspaceFile.path, WorkspaceFile.size,
        WorkspaceFile.sha256, WorkspaceFile.media_type, WorkspaceFile.generation).where(
            WorkspaceFile.run_id == row.run_id).order_by(WorkspaceFile.path))).all()
    if run is None:
        run = (await session.execute(select(AgentRun.task_type, AgentRun.status, AgentRun.result_data).where(
            AgentRun.owner_id == owner, AgentRun.id == run_id))).one_or_none()
    stale = run and ((row.status == 'ready' and report_fingerprint(run) != row.source_hash)
                    or (row.status in ('queued', 'processing') and run.status not in ('completed', 'paused')))
    bundle = getattr(row, 'bundle', 'core')
    return {'status': 'stale' if stale else row.status, 'bundle': bundle, 'generation': row.generation,
        'ready_generation': row.ready_generation,
        'attempts': row.attempts, 'error': row.error, 'enabled': settings.TASK_WORKSPACE_ENABLED,
        'files': [{'id': str(f.id), 'path': f.path, 'size': f.size, 'sha256': f.sha256,
                   'media_type': f.media_type, 'generation': f.generation} for f in files],
        'max_file_bytes': MAX_FILE_BYTES, 'max_total_bytes': MAX_RICH_TOTAL_BYTES if bundle == 'rich' else MAX_TOTAL_BYTES}


class WorkspaceStore(MobileJobStore):
    async def enqueue(self, owner, run_id, *, bundle: str = 'core'):
        if not settings.TASK_WORKSPACE_ENABLED:
            raise HTTPException(409, '任务文件导出尚未启用')
        bundle_name = 'rich' if bundle == 'rich' else 'core'
        async with self.transaction() as session:
            run = await session.scalar(select(AgentRun).where(
                AgentRun.owner_id == owner, AgentRun.id == run_id).with_for_update())
            if run is None:
                raise HTTPException(404, '执行记录不存在')
            if run.task_type not in TITLES or run.status not in ('completed', 'paused') or not run.result_data:
                raise HTTPException(409, '请等待任务生成报告后再导出')
            current = await session.get(TaskWorkspace, run_id)
            bundle_satisfies = current is not None and (
                getattr(current, 'bundle', 'core') == bundle_name
                or (bundle_name == 'core' and getattr(current, 'bundle', 'core') == 'rich')
            )
            if current and bundle_satisfies and current.status in ('queued', 'processing', 'ready') and current.source_hash == report_fingerprint(run):
                return await workspace_view(session, owner, run_id, run=run)
            await queue_workspace(session, run, bundle=bundle_name)
            view = await workspace_view(session, owner, run_id)
        await publish_execution_event(owner, f'run:{run_id}')
        await publish_worker_wakeup()
        return view

    async def claim_next(self):
        if not settings.TASK_WORKSPACE_ENABLED:
            return None
        async with self.transaction() as session:
            now = await session.scalar(select(func.clock_timestamp()))
            row = await session.scalar(select(TaskWorkspace).join(AgentRun, AgentRun.id == TaskWorkspace.run_id)
                .join(User, User.id == TaskWorkspace.owner_id).where(User.is_active.is_(True),
                    AgentRun.owner_id == TaskWorkspace.owner_id, AgentRun.status.in_(('completed', 'paused')),
                    TaskWorkspace.next_attempt_at <= now,
                    or_(TaskWorkspace.status == 'queued', (TaskWorkspace.status == 'processing') &
                        (TaskWorkspace.lease_until <= now))).order_by(TaskWorkspace.updated_at, TaskWorkspace.run_id)
                .with_for_update(of=TaskWorkspace, skip_locked=True).limit(1))
            if row is None:
                return None
            owner, run_id = row.owner_id, row.run_id
            if row.attempts >= MAX_ATTEMPTS:
                row.status, row.error, row.lease_token, row.lease_until = 'failed', 'export_interrupted', None, None
                claim = None
            else:
                claim = await self._claim(session, row, now)
        await publish_execution_event(owner, f'run:{run_id}')
        return claim

    async def _claim(self, session, row, now):
        run = await session.scalar(select(AgentRun).where(
            AgentRun.id == row.run_id, AgentRun.owner_id == row.owner_id))
        checkpoint = await session.get(TaskCheckpoint, row.run_id)
        memory = checkpoint.memory if checkpoint and checkpoint.owner_id == row.owner_id else {}
        if row.source_hash != report_fingerprint(run):
            row.generation += 1
            row.source_hash = report_fingerprint(run)
        row.status, row.attempts = 'processing', row.attempts + 1
        row.lease_token, row.lease_until = uuid.uuid4(), now + timedelta(seconds=LEASE_SECONDS)
        bundle = getattr(row, 'bundle', 'core')
        payload = {
            'version': VERSION_RICH if bundle == 'rich' else 1,
            **({'action': 'export_report'} if bundle == 'rich' else {}),
            'manifest': {
                'run_id': str(run.id), 'generation': row.generation, 'task_type': run.task_type,
                'status': run.status, 'source_refs': {k: str(v)[:100] for k, v in (run.input_data or {}).items()
                    if k in ('resume_document_id', 'jd_document_id', 'match_run_id')}},
            'report': run.result_data or {}, 'memory': memory,
        }
        return {'owner': row.owner_id, 'run_id': row.run_id, 'generation': row.generation,
                'token': row.lease_token, 'source_hash': row.source_hash, 'payload': payload}

    async def _guard(self, session, claim):
        # Lock order matches task completion, enqueue and parent deletion.
        run = await session.scalar(select(AgentRun).where(AgentRun.id == claim['run_id'],
            AgentRun.owner_id == claim['owner'], AgentRun.status.in_(('completed', 'paused'))).with_for_update())
        row = await session.scalar(select(TaskWorkspace).where(TaskWorkspace.run_id == claim['run_id'],
            TaskWorkspace.owner_id == claim['owner'], TaskWorkspace.generation == claim['generation'],
            TaskWorkspace.status == 'processing', TaskWorkspace.lease_token == claim['token'],
            TaskWorkspace.lease_until > func.clock_timestamp()).with_for_update())
        if run is None or row is None or report_fingerprint(run) != claim['source_hash']:
            raise MobileLeaseLost()
        return row

    async def publish(self, claim, encoded):
        files = verify_export(claim['payload'], encoded)  # Validate outside the transaction too.
        async with self.transaction() as session:
            row = await self._guard(session, claim)
            await session.execute(delete(WorkspaceFile).where(WorkspaceFile.run_id == row.run_id))
            for item in files:
                session.add(WorkspaceFile(id=uuid.uuid5(row.run_id, f"workspace:{row.generation}:{item['path']}"),
                    run_id=row.run_id, generation=row.generation, **item))
            row.status, row.ready_generation = 'ready', row.generation
            row.error, row.lease_token, row.lease_until = None, None, None
        await publish_execution_event(claim['owner'], f"run:{claim['run_id']}")

    async def failed(self, claim):
        async with self.transaction() as session:
            row = await self._guard(session, claim)
            row.error = 'export_unavailable'
            row.status = 'failed' if row.attempts >= MAX_ATTEMPTS else 'queued'
            row.next_attempt_at = func.clock_timestamp() + timedelta(seconds=min(30, 2 ** row.attempts))
            row.lease_token = row.lease_until = None
        await publish_execution_event(claim['owner'], f"run:{claim['run_id']}")


async def download_file(session, owner, run_id, file_id):
    row = (await session.execute(select(WorkspaceFile.path, WorkspaceFile.data, WorkspaceFile.media_type,
        WorkspaceFile.sha256).join(TaskWorkspace, TaskWorkspace.run_id == WorkspaceFile.run_id)
        .join(AgentRun, AgentRun.id == TaskWorkspace.run_id).where(AgentRun.owner_id == owner,
            TaskWorkspace.owner_id == owner, AgentRun.id == run_id, WorkspaceFile.id == file_id))).one_or_none()
    if row is None:
        raise HTTPException(404, '任务文件不存在或不可访问')
    return row


workspace_store = WorkspaceStore()
