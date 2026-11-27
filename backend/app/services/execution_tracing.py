"""Bounded metadata spans; an unavailable observer must not replay paid work."""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass

import anyio
from sqlalchemy import func, select, update

from app.core.database import AsyncSessionLocal
from app.core.execution_context import ExecutionContext, execution_context
from app.core.models import CreditEntry, ExecutionSpan

logger = logging.getLogger(__name__)


@dataclass
class Observation:
    cache_hit: bool = False
    failed: bool = False


async def record_timings(context, rows):
    """Publish bounded metadata in one batch after inference, not per token/stage."""
    if context is None or not rows:
        return
    with anyio.CancelScope(shield=True):
        try:
            async with asyncio.timeout(3), AsyncSessionLocal() as session:
                session.add_all([ExecutionSpan(owner_id=context.owner_id, execution_id=context.execution_id,
                    parent_id=context.span_id, name=row['name'], kind=row['kind'], status=row['status'],
                    duration_ms=row['duration_ms'], started_at=row['started_at'], ended_at=row['ended_at'])
                    for row in rows[:32]])
                await session.commit()
        except Exception as exc:
            logger.warning('环节耗时未保存（%s）', type(exc).__name__)


@asynccontextmanager
async def trace_span(owner, execution_id, name, kind='stage'):
    owner = uuid.UUID(str(owner))
    parent = execution_context.get()
    identifier = uuid.uuid4()
    began = time.monotonic()
    stored = False
    observation = Observation()
    try:
        async with asyncio.timeout(3), AsyncSessionLocal() as s:
            s.add(ExecutionSpan(id=identifier, owner_id=owner, execution_id=execution_id,
                parent_id=parent.span_id if parent and parent.owner_id == owner and parent.execution_id == execution_id else None,
                name=name[:100], kind=kind))
            await s.commit()
            stored = True
    except Exception as exc:
        logger.warning('执行观测暂不可用（%s）', type(exc).__name__)
    token = execution_context.set(ExecutionContext(owner, execution_id, identifier if stored else None))
    status, error = 'completed', None
    try:
        yield observation
    except BaseException as exc:
        status = 'cancelled' if isinstance(exc, asyncio.CancelledError) else 'failed'
        error = type(exc).__name__[:80]
        raise
    finally:
        try:
            execution_context.reset(token)
        except ValueError:
            # Streaming generators may be closed by the ASGI cleanup task.
            current = execution_context.get()
            if current and current.span_id == identifier:
                execution_context.set(parent)
        if observation.failed and status == 'completed':
            status, error = 'failed', 'reported_error'
        if stored:
            with anyio.CancelScope(shield=True):
                try:
                    async with asyncio.timeout(3), AsyncSessionLocal() as s:
                        await s.execute(update(ExecutionSpan).where(ExecutionSpan.id == identifier,
                            ExecutionSpan.owner_id == owner).values(status=status, error_code=error,
                            cache_hit=observation.cache_hit, duration_ms=max(0, round((time.monotonic()-began)*1000)),
                            ended_at=func.clock_timestamp()))
                        await s.commit()
                except Exception as exc:
                    logger.warning('执行观测结尾未确认（%s）', type(exc).__name__)


async def trace_view(session, owner, execution_id):
    identifiers = list(dict.fromkeys(execution_id if isinstance(execution_id, list) else [execution_id]))[:4]
    owned = (ExecutionSpan.owner_id == owner, ExecutionSpan.execution_id.in_(identifiers))
    rows = (await session.scalars(select(ExecutionSpan).where(ExecutionSpan.owner_id == owner,
        ExecutionSpan.execution_id.in_(identifiers)).order_by(ExecutionSpan.started_at, ExecutionSpan.id).limit(201))).all()
    # Aggregate the full owned trace in SQL, independently of the display cap.
    stats = (await session.execute(select(func.count(),
        func.count().filter(ExecutionSpan.duration_ms.is_not(None)),
        func.count().filter(ExecutionSpan.ended_at.is_(None)),
        func.sum(ExecutionSpan.duration_ms).filter(ExecutionSpan.kind.in_(('queue', 'local_queue')))
        ).where(*owned))).one()
    groups = (await session.execute(select(ExecutionSpan.kind, ExecutionSpan.name, func.count(),
        func.count(ExecutionSpan.duration_ms), func.sum(ExecutionSpan.duration_ms),
        func.avg(ExecutionSpan.duration_ms), func.max(ExecutionSpan.duration_ms),
        func.percentile_cont(.95).within_group(ExecutionSpan.duration_ms))
        .where(*owned).group_by(ExecutionSpan.kind, ExecutionSpan.name)
        .order_by(func.sum(ExecutionSpan.duration_ms).desc().nulls_last(), ExecutionSpan.kind, ExecutionSpan.name)
        .limit(65))).all()
    ledger = (await session.execute(select(CreditEntry.status, func.count(),
        func.coalesce(func.sum(CreditEntry.delta_units), 0)).where(CreditEntry.user_id == owner,
        CreditEntry.execution_id.in_(identifiers), CreditEntry.kind == 'usage').group_by(CreditEntry.status))).all()
    return {'spans': [{'id': str(r.id), 'parent_id': str(r.parent_id) if r.parent_id else None,
        'name': r.name, 'kind': r.kind, 'status': r.status, 'model': r.model, 'cache_hit': r.cache_hit,
        'duration_ms': r.duration_ms, 'error_code': r.error_code, 'input_tokens': r.input_tokens,
        'output_tokens': r.output_tokens, 'started_at': r.started_at.isoformat(),
        'ended_at': r.ended_at.isoformat() if r.ended_at else None} for r in rows[:200]],
        'has_more': len(rows) > 200, 'billing_status': 'pending' if any(r[0] == 'pending' for r in ledger) else
            'settled' if ledger else 'unavailable',
        'credits_used': int(sum(max(0, -r[2]) for r in ledger if r[0] == 'settled')) / 1000 if ledger else None,
        'charge_count': sum(r[1] for r in ledger),
        'timing': {'total_spans': stats[0], 'timed_spans': stats[1], 'unfinished_spans': stats[2],
            'queue_ms': int(stats[3]) if stats[3] is not None else None,
            'groups': [{'kind': g[0], 'name': g[1], 'count': g[2], 'timed_count': g[3],
                'total_ms': int(g[4]) if g[4] is not None else None,
                'average_ms': round(float(g[5])) if g[5] is not None else None,
                'max_ms': g[6], 'p95_ms': round(float(g[7])) if g[7] is not None else None} for g in groups[:64]],
            'has_more_groups': len(groups) > 64,
            'scope': '按环节累计已记录耗时；父子调用和并行阶段存在重叠，不能相加为端到端耗时。P95 在样本较少时仅供排查。'},
        'scope': '仅展示已记录调用；并行阶段耗时不能直接相加为总耗时。'}
