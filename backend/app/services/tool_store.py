"""Short transactions persist quotas, audit receipts and research checkpoints."""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.models import ToolAttempt, ToolSession, User


class ToolQuotaExceeded(Exception):
    pass


class ResearchBusy(Exception):
    pass


class ToolStore:
    def __init__(self, factory=None):
        self.factory = factory or AsyncSessionLocal

    async def ensure(self, context):
        async with self.factory() as s:
            await s.execute(insert(ToolSession).values(**context).on_conflict_do_nothing(index_elements=["id"]))
            row = await s.scalar(select(ToolSession).where(ToolSession.id == context["id"]).with_for_update())
            if row.owner_id != context["owner_id"]:
                raise PermissionError("工具执行上下文不属于当前用户")
            # The API supplies fresh authorization; it can narrow, never widen,
            # a resumed allowance. New authorization requires a fresh session.
            row.web_authorized = row.web_authorized and context["web_authorized"]
            await s.commit()
            return {
                "attempts": row.attempts,
                "web_attempts": row.web_attempts,
                "max_attempts": row.max_attempts,
                "max_web_attempts": row.max_web_attempts,
                "blocked": bool(row.blocked_code),
            }

    async def reserve(self, identifier, owner_id, *, tool, provider, args_hash, web):
        async with self.factory() as s:
            row = await s.scalar(
                select(ToolSession)
                .where(ToolSession.id == identifier, ToolSession.owner_id == owner_id)
                .with_for_update()
            )
            active = await s.scalar(select(User.is_active).where(User.id == owner_id))
            if row is None or not active or (web and not row.web_authorized):
                raise PermissionError("工具权限未授权或已失效")
            if row.blocked_code:
                raise PermissionError("本次工具执行已停止，请检查权限或额度后新建请求")
            if row.deadline <= datetime.now(UTC):
                raise ToolQuotaExceeded("工具执行已达到总耗时上限")
            if row.attempts >= row.max_attempts or (web and row.web_attempts >= row.max_web_attempts):
                raise ToolQuotaExceeded("工具调用尝试次数已达到上限（含重试和替代来源）")
            row.attempts += 1
            row.web_attempts += int(web)
            receipt = ToolAttempt(session_id=identifier, tool=tool, provider=provider, args_hash=args_hash)
            s.add(receipt)
            await s.commit()
            return receipt.id

    async def finish(self, identifier, *, status, error_code=None, duration_ms=None, result_count=None, terminal=False):
        async with self.factory() as s:
            row = await s.get(ToolAttempt, identifier)
            if row:
                row.status, row.error_code, row.duration_ms, row.result_count = (
                    status,
                    error_code,
                    duration_ms,
                    result_count,
                )
                if terminal:
                    parent = await s.get(ToolSession, row.session_id)
                    parent.blocked_code = error_code or "execution_stopped"
                await s.commit()

    async def reject(self, identifier, *, tool, args_hash, error_code, terminal=True):
        async with self.factory() as s:
            parent = await s.get(ToolSession, identifier)
            if terminal:
                parent.blocked_code = error_code
            receipt = ToolAttempt(
                    session_id=identifier,
                    tool=tool[:80],
                    provider="policy",
                    args_hash=args_hash,
                    status="blocked",
                    error_code=error_code,
                )
            s.add(receipt)
            await s.commit()
            return receipt.id

    async def reuse(self, identifier, owner_id, *, tool, args_hash, web, result_count):
        async with self.factory() as s:
            parent = await s.get(ToolSession, identifier)
            active = await s.scalar(select(User.is_active).where(User.id == owner_id))
            if (
                not parent
                or parent.owner_id != owner_id
                or not active
                or parent.blocked_code
                or (web and not parent.web_authorized)
                or parent.deadline <= datetime.now(UTC)
            ):
                raise PermissionError("复用结果的执行资格已失效")
            s.add(
                ToolAttempt(
                    session_id=identifier,
                    tool=tool,
                    provider="cache",
                    args_hash=args_hash,
                    status="reused",
                    duration_ms=0,
                    result_count=result_count,
                )
            )
            await s.commit()

    async def claim_plan(self, identifier, owner_id):
        async with self.factory() as s:
            row = await s.scalar(
                select(ToolSession)
                .where(ToolSession.id == identifier, ToolSession.owner_id == owner_id)
                .with_for_update()
            )
            now = datetime.now(UTC)
            if not row or row.blocked_code or row.deadline <= now:
                raise ToolQuotaExceeded("调研执行资格失效，请新建任务")
            if row.plan_token and row.plan_lease_until and row.plan_lease_until > now:
                raise ResearchBusy("该调研计划正在执行，请等待当前执行完成")
            if row.plan_token:
                await s.execute(
                    update(ToolAttempt)
                    .where(ToolAttempt.session_id == identifier, ToolAttempt.status == "running")
                    .values(status="unknown", error_code="execution_interrupted")
                )
            row.plan_token = uuid.uuid4()
            row.plan_lease_until = min(
                row.deadline, now + timedelta(seconds=settings.TOOL_CALL_TIMEOUT * settings.TOOL_WEB_MAX_ATTEMPTS + 15)
            )
            await s.commit()
            return row.plan_token

    async def release_plan(self, identifier, token):
        async with self.factory() as s:
            await s.execute(
                update(ToolSession)
                .where(ToolSession.id == identifier, ToolSession.plan_token == token)
                .values(plan_token=None, plan_lease_until=None)
            )
            await s.commit()

    async def plan(self, identifier, owner_id, value=None, token=None):
        async with self.factory() as s:
            row = await s.scalar(
                select(ToolSession)
                .where(ToolSession.id == identifier, ToolSession.owner_id == owner_id)
                .with_for_update()
            )
            if row is None:
                raise PermissionError("调研任务不存在或不可访问")
            if value is not None:
                now = datetime.now(UTC)
                if token is None or row.plan_token != token or not row.plan_lease_until or row.plan_lease_until <= now:
                    raise ResearchBusy("调研执行租约已失效，停止旧执行器写入")
                row.plan = value
                row.plan_lease_until = min(
                    row.deadline,
                    now + timedelta(seconds=settings.TOOL_CALL_TIMEOUT * settings.TOOL_WEB_MAX_ATTEMPTS + 15),
                )
                await s.commit()
            return dict(row.plan or {})
