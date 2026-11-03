"""Server-owned read scope: explicit public knowledge plus the caller's files.

Publication lives in PostgreSQL, so stale vectors/caches cannot grant access.
Document lists, edits, deletion and workflow inputs remain owner-only.
"""
from fastapi import HTTPException
from sqlalchemy import or_, select

from app.core.models import Document, User


def public_document_clause():
    active_owners = select(User.id).where(User.is_active.is_(True))
    return ((Document.visibility == 'public') & (Document.document_type == 'knowledge')
            & (Document.status == 'ready') & Document.owner_id.in_(active_owners))


def readable_document_clause(owner_id):
    return or_(Document.owner_id == owner_id, public_document_clause())


async def public_document_ids(session, *, document_type=None):
    if document_type is not None and document_type != 'knowledge':
        return []
    return [str(value) for value in (await session.scalars(
        select(Document.id).where(public_document_clause())
    )).all()]


async def readable_document(session, identifier, owner_id):
    document = await session.scalar(select(Document).where(
        Document.id == identifier, readable_document_clause(owner_id),
    ).execution_options(populate_existing=True))
    if document is None:
        raise HTTPException(404, '文件不存在或不可访问')
    return document
