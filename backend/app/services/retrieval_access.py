"""Final, database-owned visibility and index checks before retrieved text enters a model."""

import uuid

from sqlalchemy import select

from app.core.models import Document, DocumentSearchIndex
from app.services.document_access import public_document_clause, readable_document_clause


async def readable_results(
    session,
    owner_id,
    results,
    *,
    document_type=None,
    index_signature=None,
    allowed_document_ids=None,
    public_only: bool = False,
):
    ids = {uuid.UUID(row["document_id"]) for row in results}
    if not ids:
        return []
    visibility_clause = public_document_clause() if public_only else readable_document_clause(owner_id)
    statement = select(Document.id, Document.filename, Document.visibility).where(
        Document.id.in_(ids), visibility_clause, Document.status == "ready"
    )
    if public_only:
        statement = statement.where(Document.document_type == "knowledge")
    if allowed_document_ids is not None:
        statement = statement.where(Document.id.in_([uuid.UUID(str(i)) for i in allowed_document_ids]))
    if index_signature is not None:
        statement = statement.join(DocumentSearchIndex, DocumentSearchIndex.document_id == Document.id).where(
            DocumentSearchIndex.status == "ready", DocumentSearchIndex.signature == index_signature
        )
    if document_type is not None:
        statement = statement.where(Document.document_type == document_type)
    allowed = {
        str(identifier): (title, visibility)
        for identifier, title, visibility in (await session.execute(statement)).all()
    }
    return [
        {
            **row,
            "chunk_metadata": {
                **(row.get("chunk_metadata") or {}),
                "title": allowed[row["document_id"]][0],
                "visibility": allowed[row["document_id"]][1],
            },
        }
        for row in results
        if row["document_id"] in allowed
    ]
