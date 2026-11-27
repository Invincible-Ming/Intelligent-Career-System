"""Owned execution views and deterministic file export using existing login sessions."""
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.models import MobileJob, MockInterviewSession
from app.security.auth import CurrentUser
from app.services.executions import execution_detail, list_executions, parse_id
from app.services.task_workspace import download_file, workspace_store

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


def workspace_run(execution_id):
    prefix, identifier = parse_id(execution_id)
    if prefix != 'run':
        from fastapi import HTTPException
        raise HTTPException(404, '此执行类型没有文件工作区')
    return identifier


class WorkspaceExportBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    bundle: Literal['core', 'rich'] = 'core'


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
