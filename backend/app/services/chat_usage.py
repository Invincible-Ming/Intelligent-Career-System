"""Public per-reply timing and committed ledger totals, without wallet subtraction."""

import time
import uuid

from sqlalchemy import select

from app.core.execution_context import execution_context
from app.core.models import CreditEntry
from app.services.credits import UNITS, credit_actor


def current_summary(owner_id):
    actor = credit_actor.get()
    return actor.summary if actor is not None and str(actor.owner_id) == str(owner_id) else None


def reply_metadata(started, summary):
    stats = {'duration_ms': max(0, round((time.monotonic() - started) * 1000)),
             **(summary.snapshot() if summary is not None else
                {'credits_used': None, 'billing_status': 'unavailable'})}
    metadata = {'reply_stats': stats}
    identity = execution_context.get()
    if identity is not None:
        metadata['execution_root'] = identity.execution_id
    if summary is not None and summary.receipts:
        # Only persisted in message metadata, not returned to clients.
        metadata['_reply_charge_ids'] = [str(identifier) for identifier in summary.receipts]
    return metadata


async def history_stats(session, owner_id, rows):
    """Resolve rare delayed/expired settlements with one owner-scoped batch read."""
    result, pending = {}, {}
    for row in rows:
        metadata = row.meta_data or {}
        stats = metadata.get('reply_stats')
        if not isinstance(stats, dict):
            continue  # Older replies have no reliable total; never invent one.
        result[row.id] = dict(stats)
        if stats.get('billing_status') == 'pending':
            identifiers = set()
            for value in metadata.get('_reply_charge_ids', []):
                try:
                    identifiers.add(uuid.UUID(str(value)))
                except (ValueError, TypeError):
                    pass
            if identifiers:
                pending[row.id] = identifiers
    if pending:
        identifiers = set().union(*pending.values())
        records = (await session.execute(select(CreditEntry.id, CreditEntry.status, CreditEntry.delta_units).where(
            CreditEntry.user_id == owner_id, CreditEntry.kind == 'usage', CreditEntry.id.in_(identifiers),
        ))).all()
        ledger = {identifier: (status, units) for identifier, status, units in records}
        for identifier, charges in pending.items():
            result[identifier]['credits_used'] = sum(max(0, -ledger[charge][1]) for charge in charges if charge in ledger) / UNITS
            result[identifier]['billing_status'] = ('settled' if all(
                charge in ledger and ledger[charge][0] in ('settled', 'released') for charge in charges) else 'pending')
    return result
