"""Authenticated wallets and audited, administrator-only credit grants."""
import uuid
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.config import settings
from app.core.database import get_db
from app.core.models import CreditEntry, CreditWallet, User
from app.security.auth import CurrentUser, require_admin
from app.services.credits import UNITS, check_in, entry_response, grant_credits, wallet_info

router = APIRouter(prefix="/credits", tags=["积分"])
DatabaseSession = Annotated[AsyncSession, Depends(get_db, scope="request")]
AdminUser = Annotated[User, Depends(require_admin)]


class CreditGrantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    request_id: uuid.UUID
    points: Decimal = Field(gt=0, le=100000, max_digits=9, decimal_places=3)
    reason: str = Field(min_length=2, max_length=200)


@router.get("/me")
async def my_credits(user: CurrentUser, session: DatabaseSession):
    return await wallet_info(session, user.id)


@router.post("/check-in")
async def daily_check_in(user: CurrentUser, session: DatabaseSession):
    return await check_in(session, user.id)


@router.get("/entries")
async def my_entries(user: CurrentUser, session: DatabaseSession,
                     offset: int = Query(default=0, ge=0, le=100000),
                     limit: int = Query(default=20, ge=1, le=100),
                     kind: Literal["initial", "checkin", "usage", "admin_grant"] | None = None,
                     status: Literal["pending", "settled", "released"] | None = None):
    conditions = [CreditEntry.user_id == user.id]
    if kind is not None:
        conditions.append(CreditEntry.kind == kind)
    if status is not None:
        conditions.append(CreditEntry.status == status)
    rows = (await session.execute(select(CreditEntry, User.username).outerjoin(User, User.id == CreditEntry.actor_id)
                                  .where(*conditions)
                                  .order_by(CreditEntry.created_at.desc(), CreditEntry.id.desc())
                                  .offset(offset).limit(limit + 1))).all()
    return {"has_more": len(rows) > limit,
            "items": [entry_response(row, actor_username=actor) for row, actor in rows[:limit]]}


@router.get("/admin/users")
async def credit_users(user: AdminUser, session: DatabaseSession,
                       query: str = Query(default="", max_length=32),
                       offset: int = Query(default=0, ge=0, le=100000),
                       limit: int = Query(default=20, ge=1, le=100)):
    balance = func.coalesce(CreditWallet.balance_units, settings.CREDITS_INITIAL_POINTS * UNITS)
    reserved = func.coalesce(CreditWallet.reserved_units, 0)
    stmt = select(User.id, User.username, User.is_active, User.is_admin, balance, reserved).outerjoin(
        CreditWallet, CreditWallet.user_id == User.id,
    ).order_by(User.username, User.id).offset(offset).limit(limit + 1)
    if query.strip():
        stmt = stmt.where(User.username.icontains(query.strip(), autoescape=True))
    rows = (await session.execute(stmt)).all()
    return {"has_more": len(rows) > limit, "items": [
        {"id": str(identifier), "username": name, "is_active": active, "is_admin": admin,
         "balance": total / UNITS, "reserved": held / UNITS, "available": (total - held) / UNITS}
        for identifier, name, active, admin, total, held in rows[:limit]
    ]}


@router.post("/admin/users/{user_id}/grants")
async def grant_user_credits(user_id: uuid.UUID, body: CreditGrantRequest, user: AdminUser, session: DatabaseSession):
    return await grant_credits(session, actor_id=user.id, user_id=user_id, points=body.points,
                               reason=body.reason, request_id=body.request_id)


@router.get("/admin/grants")
async def credit_grants(user: AdminUser, session: DatabaseSession, user_id: uuid.UUID | None = None,
                        offset: int = Query(default=0, ge=0, le=100000),
                        limit: int = Query(default=20, ge=1, le=100)):
    target, actor = aliased(User), aliased(User)
    stmt = select(CreditEntry, target.username, actor.username).join(target, target.id == CreditEntry.user_id).outerjoin(
        actor, actor.id == CreditEntry.actor_id,
    ).where(CreditEntry.kind == "admin_grant").order_by(CreditEntry.created_at.desc(), CreditEntry.id.desc())
    if user_id is not None:
        stmt = stmt.where(CreditEntry.user_id == user_id)
    rows = (await session.execute(stmt.offset(offset).limit(limit + 1))).all()
    return {"has_more": len(rows) > limit, "items": [
        {**entry_response(row, actor_username=actor_name), "user_id": str(row.user_id), "username": name}
        for row, name, actor_name in rows[:limit]
    ]}
