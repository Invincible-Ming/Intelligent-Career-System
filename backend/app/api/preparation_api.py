"""Owned, bounded multi-step preparation over existing paid task submissions."""
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.schemas import MatchRequest
from app.security.auth import CurrentUser
from app.services.preparations import preparation_store
from app.services.task_events import preparation_channel, stream_state_events

router = APIRouter(prefix='/preparations', tags=['一站式求职准备'])


class PreparationRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    request_id: UUID
    match: MatchRequest
    outputs: list[Literal['interview', 'learning']] = Field(default_factory=lambda: ['interview', 'learning'], max_length=2)
    difficulty: Literal['junior', 'intermediate', 'senior'] = 'intermediate'
    question_count: int = Field(default=8, ge=3, le=15)
    available_weeks: int = Field(default=4, ge=1, le=24)
    hours_per_week: int = Field(default=10, ge=1, le=40)

    @field_validator('outputs')
    @classmethod
    def unique_outputs(cls, values):
        return list(dict.fromkeys(values))


class ContinuePreparation(BaseModel):
    model_config = ConfigDict(extra='forbid')
    request_id: UUID
    expected_job_id: UUID | None = None
    feedback: str | None = Field(default=None, max_length=2000)
    accept_repeat_cost: bool = Field(default=False, strict=True)
    accept_configuration_change: bool = Field(default=False, strict=True)
    confirm_completion: bool = Field(default=False, strict=True)


@router.post('', status_code=202)
async def create(body: PreparationRequest, user: CurrentUser):
    return await preparation_store.create(user.id, body.request_id, body.model_dump(mode='json', exclude={'request_id'}))


@router.get('')
async def index(user: CurrentUser, limit: int = Query(20, ge=1, le=50)):
    return await preparation_store.list(user.id, limit=limit)


@router.get('/{identifier}')
async def detail(identifier: UUID, user: CurrentUser):
    return await preparation_store.read(user.id, identifier)


@router.get('/{identifier}/events')
async def events(identifier: UUID, user: CurrentUser):
    async def fetch():
        return await preparation_store.read(user.id, identifier)

    await fetch()
    return StreamingResponse(
        stream_state_events(
            preparation_channel(user.id, identifier),
            fetch,
            lambda plan: plan["status"] in ("completed", "cancelled"),
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.delete('/{identifier}')
async def cancel(identifier: UUID, user: CurrentUser):
    return await preparation_store.cancel(user.id, identifier)


@router.post('/{identifier}/continue', status_code=202)
async def resume(identifier: UUID, body: ContinuePreparation, user: CurrentUser):
    return await preparation_store.continue_plan(user.id, identifier, **body.model_dump())
