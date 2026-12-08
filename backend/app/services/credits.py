"""Transactional points ledger. No prompts, API keys or document text are stored here."""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone

import anyio
from fastapi import HTTPException
from langchain_core.callbacks import AsyncCallbackHandler
from sqlalchemy import case, func, select, text
from sqlalchemy.dialects.postgresql import insert

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.execution_context import ExecutionContext, execution_context
from app.core.models import CreditEntry, CreditWallet, ExecutionSpan, User
from app.services.model_metrics import ModelObservation, usage_metrics

logger = logging.getLogger(__name__)
UNITS = 1000
BEIJING = timezone(timedelta(hours=8))


class InsufficientCredits(BaseException):
    """Must escape agent retries, optional-tool fallbacks and model-error wrappers."""

    def __init__(self, message=None):
        super().__init__(message or "可用积分不足以预留本次模型调用，请签到领取积分后重试，或缩短输入。")


class DailyModelBudgetExceeded(InsufficientCredits):
    """Pre-provider refusal, shared across every billed user and worker."""
    def __init__(self):
        super().__init__("全站今日模型调用预算已用完，请明日重试或联系管理员调整预算。")


def utc_day_start():
    now = datetime.now(UTC)
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


@dataclass(frozen=True)
class CreditActor:
    owner_id: uuid.UUID
    operation: str
    summary: BillingSummary = field(default_factory=lambda: BillingSummary())


@dataclass
class BillingSummary:
    """Request-local receipts; children share this object, never another request's wallet delta."""

    receipts: dict[uuid.UUID, tuple[str, int]] = field(default_factory=dict)

    def pending(self, identifier):
        self.receipts.setdefault(identifier, ('pending', 0))

    def settled(self, identifier, status, units):
        self.receipts[identifier] = (status, max(0, units))

    def snapshot(self):
        return {'credits_used': sum(units for _, units in self.receipts.values()) / UNITS,
                'billing_status': 'pending' if any(status == 'pending' for status, _ in self.receipts.values()) else 'settled'}


credit_actor: ContextVar[CreditActor | None] = ContextVar("credit_actor", default=None)


@contextmanager
def billing_scope(owner_id, operation, *, execution_id=None):
    owner = uuid.UUID(str(owner_id))
    previous = execution_context.get()
    identity = execution_context.set(ExecutionContext(owner, execution_id)) if execution_id else None
    if previous and previous.owner_id != owner and identity is None:
        identity = execution_context.set(None)
    token = credit_actor.set(CreditActor(owner, operation[:160]))
    try:
        yield
    finally:
        credit_actor.reset(token)
        if identity is not None:
            execution_context.reset(identity)


@contextmanager
def maintenance_no_charge():
    """后台或管理员离线知识库维护调用不扣减个人钱包积分与全局应用积分预算。"""
    token = credit_actor.set(None)
    try:
        yield
    finally:
        credit_actor.reset(token)


async def ensure_wallet(session, owner_id):
    """Old and new accounts receive the gift exactly once, including across workers."""
    owner_id = uuid.UUID(str(owner_id))
    existing = await session.scalar(select(CreditWallet).where(CreditWallet.user_id == owner_id).with_for_update())
    if existing is not None:
        return existing
    # Serialize gifts across API workers. Recheck after the advisory lock so
    # two first requests for the same user cannot consume the global allowance twice.
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('credits:initial-day',0))"))
    existing = await session.scalar(select(CreditWallet).where(CreditWallet.user_id == owner_id).with_for_update())
    if existing is not None:
        return existing
    initial = settings.CREDITS_INITIAL_POINTS * UNITS
    gifted = await session.scalar(select(func.coalesce(func.sum(CreditEntry.delta_units), 0)).where(
        CreditEntry.kind == "initial", CreditEntry.created_at >= utc_day_start()))
    if gifted + initial > settings.CREDITS_INITIAL_GLOBAL_DAILY_POINTS * UNITS:
        raise HTTPException(429, "今日新账户赠送额度已达上限，请明日再注册或联系管理员。")
    created = (await session.execute(insert(CreditWallet).values(
        user_id=owner_id, balance_units=initial, reserved_units=0,
    ).on_conflict_do_nothing(index_elements=[CreditWallet.user_id]).returning(CreditWallet.user_id)))
    if created.scalar_one_or_none() is not None:
        session.add(CreditEntry(user_id=owner_id, idempotency_key=f"initial:{owner_id}",
                                kind="initial", status="settled", delta_units=initial,
                                balance_after_units=initial, settled_at=datetime.now(UTC)))
        await session.flush()
    return (await session.execute(select(CreditWallet).where(
        CreditWallet.user_id == owner_id).with_for_update())).scalar_one()


async def release_expired(session, wallet, now):
    # Every ledger writer first locks the wallet, then entries: one consistent lock order.
    entries = (await session.execute(select(CreditEntry).where(
        CreditEntry.user_id == wallet.user_id, CreditEntry.status == "pending", CreditEntry.expires_at <= now,
    ).with_for_update())).scalars().all()
    for entry in entries:
        wallet.reserved_units -= entry.reserved_units
        entry.status = "released"
        entry.settled_at = now
        entry.balance_after_units = wallet.balance_units


def wallet_response(wallet, *, now=None):
    now = now or datetime.now(UTC)
    today = now.astimezone(BEIJING).date()
    return {"balance": wallet.balance_units / UNITS, "reserved": wallet.reserved_units / UNITS,
            "available": (wallet.balance_units - wallet.reserved_units) / UNITS,
            "checked_in_today": wallet.last_checkin_date == today,
            "last_checkin_date": wallet.last_checkin_date.isoformat() if wallet.last_checkin_date else None,
            "rules": credit_rules()}


def credit_rules():
    return {"initial_points": settings.CREDITS_INITIAL_POINTS,
            "daily_checkin_points": settings.CREDITS_DAILY_CHECKIN_POINTS,
            "points_per_1000_tokens": settings.CREDITS_UNITS_PER_TOKEN,
            "timezone": "Asia/Shanghai", "precision": 3}


async def wallet_info(session, owner_id):
    owner_id = uuid.UUID(str(owner_id))
    now = datetime.now(UTC)
    wallet = await session.scalar(select(CreditWallet).where(CreditWallet.user_id == owner_id))
    if wallet is not None:
        expired_id = await session.scalar(
            select(CreditEntry.id).where(
                CreditEntry.user_id == owner_id,
                CreditEntry.status == "pending",
                CreditEntry.expires_at <= now,
            ).limit(1)
        )
        if expired_id is None:
            result = wallet_response(wallet, now=now)
            # Release the read snapshot without incurring a WAL write unless the caller has pending ORM changes.
            if not (session.new or session.dirty or session.deleted):
                await session.rollback()
            return result
    wallet = await ensure_wallet(session, owner_id)
    await release_expired(session, wallet, now)
    result = wallet_response(wallet, now=now)
    await session.commit()
    return result


async def check_in(session, owner_id, *, now=None):
    now = now or datetime.now(UTC)
    today = now.astimezone(BEIJING).date()
    wallet = await ensure_wallet(session, owner_id)
    await release_expired(session, wallet, now)
    awarded = wallet.last_checkin_date != today
    if awarded:
        amount = settings.CREDITS_DAILY_CHECKIN_POINTS * UNITS
        wallet.balance_units += amount
        wallet.last_checkin_date = today
        session.add(CreditEntry(user_id=wallet.user_id, idempotency_key=f"checkin:{wallet.user_id}:{today}",
                                kind="checkin", status="settled", delta_units=amount,
                                balance_after_units=wallet.balance_units, settled_at=now))
    result = {**wallet_response(wallet, now=now), "awarded": awarded}
    await session.commit()
    return result


def entry_response(row, *, actor_username=None):
    return {
        "id": str(row.id), "kind": row.kind, "status": row.status, "points": row.delta_units / UNITS,
        "reserved": row.reserved_units / UNITS, "model": row.model, "operation": row.operation,
        "input_tokens": row.input_tokens, "output_tokens": row.output_tokens, "usage_source": row.usage_source,
        "balance_after": row.balance_after_units / UNITS if row.balance_after_units is not None else None,
        "created_at": row.created_at.isoformat(), "note": row.note,
        "actor_id": str(row.actor_id) if row.actor_id else None, "actor_username": actor_username,
    }


async def grant_credits(session, *, actor_id, user_id, points, reason, request_id):
    """Add points and a durable receipt atomically; retries cannot add them twice."""
    key = f"admin-grant:{actor_id}:{request_id}"
    units = int(points * UNITS)
    # Serializes the request identity even if a retry changes its target account.
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})
    previous = (await session.execute(select(CreditEntry).where(CreditEntry.idempotency_key == key))).scalar_one_or_none()
    if previous and (previous.user_id != user_id or previous.delta_units != units or previous.note != reason):
        raise HTTPException(409, "同一发放编号不能用于不同账号、积分或原因")
    target = await session.get(User, user_id)
    if target is None:
        raise HTTPException(404, "账号不存在")
    if not target.is_active and previous is None:
        raise HTTPException(409, "该账号已停用，不能发放积分")
    wallet = await ensure_wallet(session, user_id)
    await release_expired(session, wallet, datetime.now(UTC))
    entry = previous
    if entry is None:
        wallet.balance_units += units
        entry = CreditEntry(
            user_id=user_id, actor_id=actor_id, idempotency_key=key, kind="admin_grant", status="settled",
            delta_units=units, balance_after_units=wallet.balance_units, operation="admin_grant", note=reason,
            settled_at=datetime.now(UTC),
        )
        session.add(entry)
        await session.flush()
    result = {"user_id": str(user_id), "username": target.username, "replayed": previous is not None,
              "entry": entry_response(entry), "wallet": wallet_response(wallet)}
    await session.commit()
    return result


def estimate_tokens(messages):
    """Conservative text preflight only; provider usage replaces this at settlement."""
    total = 0
    for message in messages:
        content = message.get("content", "")
        if isinstance(content, list):
            for part in content:
                if part.get("type") in ("image", "image_url"):
                    total += 16384  # OCR pixels are not base64 text tokens.
                else:
                    total += len(json.dumps(part, ensure_ascii=False).encode("utf-8"))
        else:
            total += len(str(content).encode("utf-8"))
        total += 32
    return total


async def available_model_tokens():
    """Read the current wallet without placing a model hold."""
    actor = credit_actor.get()
    if actor is None:
        return None
    async with AsyncSessionLocal() as session:
        wallet = await wallet_info(session, actor.owner_id)
    return round(wallet["available"] * UNITS) // settings.CREDITS_UNITS_PER_TOKEN


def estimate_tool_schema_tokens(tools):
    return len(json.dumps(tools, ensure_ascii=False, default=str).encode())


def provider_usage(usage):
    """Normalize OpenAI, LangChain and DashScope; reasoning is already part of output."""
    if usage is None:
        return None
    if hasattr(usage, "model_dump"):
        usage = usage.model_dump()
    if not isinstance(usage, dict):
        return None
    input_count = usage.get("prompt_tokens", usage.get("input_tokens"))
    output_count = usage.get("completion_tokens", usage.get("output_tokens"))
    total = usage.get("total_tokens")
    values = [value for value in (input_count, output_count, total) if value is not None]
    if not values or any(type(value) is not int or value < 0 for value in values):
        return None
    if input_count is None:
        input_count = max(0, (total or 0) - (output_count or 0))
    if output_count is None:
        output_count = max(0, (total or input_count) - input_count)
    # Some providers omit reasoning from completion_tokens, but include it in total_tokens.
    output_count = max(output_count, (total or 0) - input_count)
    return input_count, output_count


@dataclass
class ModelCharge:
    entry_id: uuid.UUID | None = None
    owner_id: uuid.UUID | None = None
    input_estimate: int = 0
    output_text: str = ""
    usage: tuple[int, int] | None = None
    completed: bool = False
    note: str = ''
    span_id: uuid.UUID | None = None
    started: float = field(default_factory=time.monotonic, repr=False)
    summary: BillingSummary | None = field(default=None, repr=False)

    @classmethod
    async def begin(cls, model, messages, output_cap, *, extra_input=0):
        charge = cls(input_estimate=estimate_tokens(messages) + extra_input)
        actor = credit_actor.get()
        context = execution_context.get()
        if actor is None:
            return charge  # Health probes/maintenance are not silently assigned to a random user.
        charge.summary = actor.summary
        charge.entry_id, charge.owner_id = uuid.uuid4(), actor.owner_id
        rate = settings.CREDITS_UNITS_PER_TOKEN
        held = (charge.input_estimate + output_cap) * rate
        async with AsyncSessionLocal() as session:
            wallet = await ensure_wallet(session, actor.owner_id)
            await release_expired(session, wallet, datetime.now(UTC))
            if wallet.balance_units - wallet.reserved_units < held:
                await session.commit()  # Persist first-time gift and stale-hold recovery even on refusal.
                raise InsufficientCredits()
            # One lock protects all users' reservations. Settlement only reduces
            # this total (actual debit is capped by the hold), so parallel calls
            # cannot each pass a stale read of the daily budget.
            await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('credits:global-spend-day',0))"))
            used = await session.scalar(select(func.coalesce(func.sum(case(
                (CreditEntry.status == "pending", CreditEntry.reserved_units),
                (CreditEntry.status == "settled", -CreditEntry.delta_units), else_=0)), 0)).where(
                CreditEntry.kind == "usage", CreditEntry.created_at >= utc_day_start()))
            if used + held > settings.CREDITS_GLOBAL_DAILY_SPEND_POINTS * UNITS:
                await session.commit()
                raise DailyModelBudgetExceeded()
            wallet.reserved_units += held
            if context and context.owner_id == actor.owner_id:
                charge.span_id = uuid.uuid4()
                session.add(ExecutionSpan(id=charge.span_id, owner_id=actor.owner_id,
                    execution_id=context.execution_id, parent_id=context.span_id, name="model", kind="model",
                    model=str(model)[:160]))
            session.add(CreditEntry(
                id=charge.entry_id, user_id=actor.owner_id, idempotency_key=f"model:{charge.entry_id}",
                kind="usage", status="pending", reserved_units=held, units_per_token=rate,
                model=str(model)[:160], operation=actor.operation,
                execution_id=context.execution_id if context and context.owner_id == actor.owner_id else None,
                span_id=charge.span_id,
                expires_at=datetime.now(UTC) + timedelta(seconds=max(settings.MODEL_TIMEOUT,
                    settings.MATCH_MODEL_TIMEOUT, settings.PLAN_MODEL_TIMEOUT, settings.KNOWLEDGE_INDEX_TIMEOUT) + 120),
            ))
            # Register before COMMIT: if its acknowledgement is interrupted,
            # report pending rather than claiming the attempt cost nothing.
            charge.summary.pending(charge.entry_id)
            await session.commit()
        return charge

    def record(self, *, usage=None, output="", completed=True):
        self.usage = provider_usage(usage) or self.usage
        self.output_text = output
        self.completed = completed

    async def settle(self):
        if self.entry_id is None:
            return
        async with AsyncSessionLocal() as session:
            # 结算要给钱包行加锁：锁等待必须有上限，否则请求已被取消仍会挂在这里。
            # 超时会回滚，pending 记录由 release_expired 的过期回收处理。
            await session.execute(text("SET LOCAL lock_timeout = '5s'"))
            wallet = (await session.execute(select(CreditWallet).where(
                CreditWallet.user_id == self.owner_id).with_for_update())).scalar_one()
            entry = await session.get(CreditEntry, self.entry_id)
            if entry.status != "pending":
                if self.summary is not None:
                    self.summary.settled(entry.id, entry.status, -entry.delta_units)
                return  # Retry/disconnect cleanup cannot debit the same receipt twice.
            if self.usage is not None:
                inputs, outputs = self.usage
                source = "provider"
            elif self.completed or self.output_text:
                inputs, outputs = self.input_estimate, len(self.output_text.encode("utf-8"))
                source = "estimated"
            else:
                inputs, outputs, source = 0, 0, "unavailable"
            requested = (inputs + outputs) * entry.units_per_token
            # A provider can exceed its advertised cap (vision/reasoning). Never spend another
            # concurrent request's reservation or create debt; record full usage, cap this receipt.
            actual = min(requested, entry.reserved_units)
            if actual < requested:
                source += "_capped"
                logger.warning("模型用量超过预留上限，已限制本次扣分，entry_id=%s", entry.id)
            wallet.reserved_units -= entry.reserved_units
            wallet.balance_units -= actual
            entry.delta_units = -actual
            entry.input_tokens, entry.output_tokens, entry.usage_source = inputs, outputs, source
            if self.note:
                entry.note = self.note[:200]
            entry.status = "settled" if (actual or self.completed) else "released"
            entry.settled_at = datetime.now(UTC)
            entry.balance_after_units = wallet.balance_units
            if entry.span_id:
                span = await session.get(ExecutionSpan, entry.span_id)
                if span and span.owner_id == self.owner_id:
                    span.status = "completed" if self.completed else "interrupted"
                    span.duration_ms = max(0, round((time.monotonic() - self.started) * 1000))
                    span.input_tokens, span.output_tokens = inputs, outputs
                    span.ended_at = datetime.now(UTC)
            await session.commit()
            if self.summary is not None:
                self.summary.settled(entry.id, entry.status, actual)

    async def _settle_with_budget(self) -> None:
        """结算带独立预算：超时只留下 pending 记录，不把失败当成功扣费。"""
        task = asyncio.create_task(self.settle())
        try:
            await asyncio.wait_for(asyncio.shield(task), settings.CREDIT_SETTLE_TIMEOUT)
        except TimeoutError:
            task.cancel()
            with anyio.CancelScope(shield=True):
                await asyncio.gather(task, return_exceptions=True)
            logger.warning("积分结算超过 %.0f 秒，保留待结算记录等待过期回收：entry_id=%s",
                           settings.CREDIT_SETTLE_TIMEOUT, self.entry_id)
        except asyncio.CancelledError:
            task.cancel()
            with anyio.CancelScope(shield=True):
                await asyncio.gather(task, return_exceptions=True)
            raise

    async def finish(self):
        # Settle partial streams even when the surrounding AnyIO/asyncio task was cancelled,
        # but never without a deadline: cancellation must not turn into an unbounded wait.
        with anyio.CancelScope(shield=True):
            task = asyncio.create_task(self._settle_with_budget())
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                await asyncio.shield(task)
                raise


class CreditModelCallback(AsyncCallbackHandler):
    """The tool-calling ChatOpenAI path does not go through BailianService."""
    raise_error = True
    run_inline = True

    def __init__(self):
        self.charges = {}
        self.observations = {}

    async def on_chat_model_start(self, serialized, messages, *, run_id, **kwargs):
        params = kwargs.get("invocation_params") or {}
        rows = [{"role": message.type, "content": message.content} for batch in messages for message in batch]
        # Tool schemas/call arguments are also input tokens, not just visible message text.
        extra = estimate_tool_schema_tokens(params.get("tools", []))
        extra += sum(len(json.dumps(getattr(message, "tool_calls", []), ensure_ascii=False).encode())
                     for batch in messages for message in batch)
        self.charges[run_id] = await ModelCharge.begin(
            params.get("model_name", params.get("model", settings.chat_model)), rows,
            params.get("max_tokens") or settings.CHAT_MAX_OUTPUT_TOKENS, extra_input=extra,
        )

        self.observations[run_id] = ModelObservation(
            params.get("model_name", params.get("model", settings.chat_model)),
            transport='langchain', cache_mode='auto')

    async def on_llm_new_token(self, token, *, run_id, **kwargs):
        observation = self.observations.get(run_id)
        if observation is not None:
            observation.token(token)

    async def on_llm_end(self, response, *, run_id, **kwargs):
        charge = self.charges.pop(run_id, None)
        if charge is None:
            return
        usage = (response.llm_output or {}).get("token_usage")
        metric_usage = usage
        finish_reason = None
        texts = []
        for batch in response.generations:
            for generation in batch:
                message = getattr(generation, "message", None)
                finish_reason = ((getattr(message, 'response_metadata', None) or {}).get('finish_reason')
                                 or (getattr(generation, 'generation_info', None) or {}).get('finish_reason')
                                 or finish_reason)
                usage = usage or getattr(message, "usage_metadata", None)
                candidates = [(getattr(message, 'response_metadata', None) or {}).get('token_usage'),
                              getattr(message, 'usage_metadata', None), usage]
                for candidate in candidates:
                    if candidate and (metric_usage is None or usage_metrics(candidate)['cached_input_tokens'] is not None):
                        metric_usage = candidate
                texts.append(str(getattr(generation, "text", "")))
                texts.append(json.dumps(getattr(message, "tool_calls", []), ensure_ascii=False))
        observation = self.observations.pop(run_id, None)
        if observation is not None:
            observation.finish(usage=metric_usage, finish_reason=finish_reason)
        charge.record(usage=usage, output="".join(texts))
        await charge.finish()

    async def on_llm_error(self, error, *, run_id, **kwargs):
        observation = self.observations.pop(run_id, None)
        if observation is not None:
            observation.finish(status='interrupted')
        charge = self.charges.pop(run_id, None)
        if charge is not None:
            await charge.finish()
