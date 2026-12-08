"""Short mobile requests submit long jobs; all work re-enters existing API guards."""
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, ValidationError

from app.api.api import MatchResumeRequest
from app.core.schemas import InterviewRequest, LearningRequest, MatchRequest
from app.security.auth import CurrentUser
from app.services.mobile_job_store import TERMINAL
from app.services.mobile_jobs import cancel_job, load_job, start_job
from app.services.task_events import job_channel, stream_state_events
from app.services.task_store import task_store

router = APIRouter(prefix="/mobile", tags=["小程序"])


class MobileJobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_request_id: UUID
    kind: Literal["match", "resume", "interview", "learning"]
    payload: dict


@router.post("/jobs", status_code=202)
async def create_mobile_job(body: MobileJobRequest, user: CurrentUser):
    schema = {"match": MatchRequest, "resume": MatchResumeRequest,
              "interview": InterviewRequest, "learning": LearningRequest}[body.kind]
    try:
        payload = schema.model_validate(body.payload).model_dump(mode="json")
    except ValidationError:
        raise HTTPException(422, "任务参数不完整或超出范围") from None
    return await start_job(owner=user.id, identifier=body.client_request_id, kind=body.kind, payload=payload)


class RetryJob(BaseModel):
    model_config = ConfigDict(extra="forbid")
    accept_repeat_cost: bool = False
    accept_configuration_change: bool = False


@router.post("/jobs/{identifier}/retry", status_code=202)
async def retry_mobile_job(identifier: UUID, body: RetryJob, user: CurrentUser):
    return await task_store.retry(user.id, identifier, accept_repeat_cost=body.accept_repeat_cost,
                                  accept_configuration_change=body.accept_configuration_change)


@router.get("/jobs/{identifier}")
async def mobile_job(identifier: UUID, user: CurrentUser):
    return await load_job(user.id, identifier)


@router.get("/jobs/{identifier}/events")
async def mobile_job_events(identifier: UUID, user: CurrentUser):
    async def fetch():
        return await load_job(user.id, identifier)

    await fetch()
    return StreamingResponse(
        stream_state_events(job_channel(user.id, identifier), fetch, lambda state: state["status"] in TERMINAL),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.delete("/jobs/{identifier}")
async def stop_mobile_job(identifier: UUID, user: CurrentUser):
    return await cancel_job(user.id, identifier)
