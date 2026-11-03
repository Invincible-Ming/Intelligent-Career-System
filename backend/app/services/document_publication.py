"""Publish only after indexing, preserving the administrator's durable intent."""
from datetime import UTC, datetime

from sqlalchemy import select

from app.core.models import DocumentSearchIndex, User


async def publish_if_requested(session, document, signature):
    if not document.publication_requested:
        return
    actor = await session.scalar(select(User).where(User.id == document.published_by)
        .execution_options(populate_existing=True)) if document.published_by else None
    if not actor or not actor.is_active or not actor.is_admin or actor.id != document.owner_id:
        document.publication_requested = False
        return
    index = await session.get(DocumentSearchIndex, document.id)
    if (document.document_type == 'knowledge' and document.status == 'ready'
            and index and index.status == 'ready' and index.signature == signature):
        document.visibility = 'public'
        document.published_at = document.published_at or datetime.now(UTC)
        document.publication_requested = False
