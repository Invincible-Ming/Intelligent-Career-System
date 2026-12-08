"""Owned execution views and deterministic file export using existing login sessions."""
from contextlib import aclosing
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import database
from app.core.database import get_db
from app.core.models import AgentRun, MobileJob, MockInterviewSession
from app.security.auth import CurrentUser
from app.services.executions import (
    execution_detail,
    execution_status,
    list_executions,
    parse_id,
    replay_skill_structure,
)
from app.services.task_events import execution_channel, job_channel, preparation_channel, stream_state_events
from app.services.task_workspace import download_file, workspace_store, workspace_view

router = APIRouter(prefix="/executions", tags=["执行记录"])
Database = Annotated[AsyncSession, Depends(get_db)]


@router.get("")
async def index(user: CurrentUser, session: Database, offset: int = Query(0, ge=0, le=100000),
                limit: int = Query(20, ge=1, le=50),
                kind: Literal["match", "interview", "learning_plan", "practice", "skill", "preparation"] | None = None):
    return await list_executions(session, user.id, offset=offset, limit=limit, kind=kind)


@router.delete("/{execution_id}")
async def remove(execution_id: str, user: CurrentUser, session: Database):
    """Delete one execution record. Run-backed entries reuse the shared run
    deletion so checkpoints and derived plans stay consistent."""
    prefix, identifier = parse_id(execution_id)
    if prefix == "run":
        from app.api.api import delete_match_run
        return await delete_match_run(user=user, run_id=identifier, session=session)
    if prefix == "job":
        job = await session.scalar(select(MobileJob).where(
            MobileJob.owner_id == user.id, MobileJob.client_request_id == identifier).with_for_update())
        if job is None:
            raise HTTPException(404, "记录不存在或不可访问")
        if job.run_id:
            from app.api.api import delete_match_run
            return await delete_match_run(user=user, run_id=UUID(str(job.run_id)), session=session)
        if job.status in ("queued", "running"):
            raise HTTPException(409, "任务正在运行，请等待完成后再删除")
        await session.execute(delete(MobileJob).where(
            MobileJob.owner_id == user.id, MobileJob.client_request_id == identifier))
        await session.commit()
        return {"message": "记录已删除", "deleted_run_ids": [str(identifier)]}
    if prefix == "practice":
        practice = await session.scalar(select(MockInterviewSession).where(
            MockInterviewSession.id == identifier, MockInterviewSession.owner_id == user.id).with_for_update())
        if practice is None:
            raise HTTPException(404, "记录不存在或不可访问")
        if practice.status == "active":
            raise HTTPException(409, "面试进行中，请结束本次练习后再删除")
        await session.execute(delete(MockInterviewSession).where(
            MockInterviewSession.id == identifier, MockInterviewSession.owner_id == user.id))
        await session.commit()
        return {"message": "记录已删除", "deleted_run_ids": [str(identifier)]}
    raise HTTPException(400, "该记录类型暂不支持删除")


@router.get("/{execution_id}")
async def detail(execution_id: str, user: CurrentUser, session: Database):
    return await execution_detail(session, user.id, execution_id)


@router.get("/{execution_id}/status")
async def status(execution_id: str, user: CurrentUser, session: Database):
    return await execution_status(session, user.id, execution_id)


@router.get("/{execution_id}/skill-draft")
async def skill_draft(execution_id: str, user: CurrentUser, session: Database, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await replay_skill_structure(session, user.id, execution_id)


@router.get("/{execution_id}/events")
async def events(execution_id: str, user: CurrentUser):
    owner = user.id
    prefix, identifier = parse_id(execution_id)
    execution_id = f"{prefix}:{identifier}"

    async def fetch():
        async with database.AsyncSessionLocal() as session:
            return await execution_status(session, owner, execution_id)

    initial = await fetch()
    if prefix == "job":
        channels = (job_channel(owner, identifier),)
        if initial["execution_id"] != execution_id:
            channels += (execution_channel(owner, initial["execution_id"]),)
    elif prefix == "preparation":
        channels = (preparation_channel(owner, identifier),)
    else:
        channels = (execution_channel(owner, execution_id),)

    def settled(state):
        return (state["status"] not in ("queued", "running", "active")
                and (state.get("workspace") or {}).get("status") not in ("queued", "processing"))

    async def stream():
        try:
            async with aclosing(stream_state_events(channels, fetch, settled, fallback_seconds=None)) as frames:
                async for frame in frames:
                    yield frame
        except HTTPException as exc:
            if exc.status_code != 404:
                raise

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


def workspace_run(execution_id):
    prefix, identifier = parse_id(execution_id)
    if prefix != 'run':
        from fastapi import HTTPException
        raise HTTPException(404, '此执行类型没有文件工作区')
    return identifier


class WorkspaceExportBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    bundle: Literal['core', 'rich'] = 'core'


@router.get('/{execution_id}/workspace')
async def workspace(execution_id: str, user: CurrentUser, session: Database):
    identifier = workspace_run(execution_id)
    if await session.scalar(select(AgentRun.id).where(AgentRun.owner_id == user.id, AgentRun.id == identifier)) is None:
        raise HTTPException(404, '执行记录不存在')
    return await workspace_view(session, user.id, identifier)


@router.post('/{execution_id}/workspace', status_code=202)
async def export(execution_id: str, user: CurrentUser, body: WorkspaceExportBody | None = Body(default=None)):
    bundle = body.bundle if body is not None else 'core'
    return await workspace_store.enqueue(user.id, workspace_run(execution_id), bundle=bundle)


@router.get('/{execution_id}/workspace/files/{file_id}')
async def download(execution_id: str, file_id: UUID, user: CurrentUser, session: Database):
    file = await download_file(session, user.id, workspace_run(execution_id), file_id)
    media = file.media_type + '; charset=utf-8' if (
        file.media_type.startswith('text/') or file.media_type == 'application/json'
    ) else file.media_type
    return Response(content=file.data, media_type=media, headers={
        'Content-Disposition': 'attachment; filename="' + file.path.rsplit('/', 1)[-1] + '"',
        'X-Content-Type-Options': 'nosniff', 'Cache-Control': 'no-store', 'ETag': '"' + file.sha256 + '"'})
