"""Enrich retrieved chunks from the PostgreSQL parsing sidecar."""
import hashlib
import uuid

from sqlalchemy import select

from app.core.database import AsyncSessionLocal
from app.core.models import DocumentParse
from app.services.retrieval_trace import retrieval_stage


async def enrich_results(results):
    async with retrieval_stage('context'):
        return await _enrich_results(results)


async def _enrich_results(results):
    ids = {uuid.UUID(r["document_id"]) for r in results if r.get("document_id")}
    if not ids:
        return results
    async with AsyncSessionLocal() as session:
        records = (await session.execute(select(
            DocumentParse.document_id, DocumentParse.chunks, DocumentParse.parents,
        ).where(DocumentParse.document_id.in_(ids)))).all()
    metadata = {(str(identifier), chunk["content_hash"]): chunk
                for identifier, chunks, _ in records for chunk in chunks}
    parents = {str(identifier): {str(parent["parent_id"]): parent["content"] for parent in saved}
               for identifier, _, saved in records}
    for result in results:
        key = (result["document_id"], hashlib.sha256(result["content"].encode()).hexdigest())
        chunk = metadata.get(key)
        if chunk:
            result["chunk_metadata"] = {k: v for k, v in chunk.items()
                                        if k not in {"content", "parent_text", "content_hash"}}
            parent = parents.get(result["document_id"], {}).get(str(chunk.get("parent_id")),
                                                                chunk.get("parent_text", ""))
            context = parent_window(parent, chunk)
            if context:
                result["parent_context"] = context
    return results


def parent_window(parent, chunk, limit=2400):
    """Expand around the hit, never copy an entire large chapter into a result."""
    if not parent:
        return None
    if len(parent) <= limit:
        return parent
    left, right = chunk.get("parent_start"), chunk.get("parent_end")
    if not isinstance(left, int) or not isinstance(right, int):
        return chunk["content"]  # Old inline-parent layouts have no reliable offsets.
    if not 0 <= left < right <= len(parent) or right - left > limit:
        return None
    start = max(0, left - (limit - (right - left)) // 2)
    start = min(start, max(0, len(parent) - limit))
    return parent[start:start + limit]
