"""Project only matched child metadata and a bounded parent window in PostgreSQL."""

import hashlib
import uuid

from sqlalchemy import Integer, String, and_, case, cast, column, func, select, true, values
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH, UUID

from app.core.database import AsyncSessionLocal
from app.core.models import Document, DocumentParse
from app.services.document_access import public_document_clause, readable_document_clause
from app.services.retrieval_trace import retrieval_stage

PARENT_WINDOW_CHARS = 2400


def projection_statement(keys, owner_id):
    hits = values(column("document_id", UUID(as_uuid=True)), column("content_hash", String)).data(keys).alias("hits")
    matched = (
        select(
            hits.c.document_id,
            hits.c.content_hash,
            DocumentParse.parents,
            func.jsonb_path_query_first(
                DocumentParse.chunks,
                cast("$[*] ? (@.content_hash == $hash)", JSONPATH),
                func.jsonb_build_object("hash", hits.c.content_hash),
                type_=JSONB,
            ).label("chunk"),
        )
        .select_from(hits)
        .join(DocumentParse, DocumentParse.document_id == hits.c.document_id)
        .join(Document, Document.id == hits.c.document_id)
        .where(
            Document.status == "ready",
            readable_document_clause(uuid.UUID(str(owner_id))) if owner_id else public_document_clause(),
        )
        .cte("matched_chunks")
        .prefix_with("MATERIALIZED")
    )
    child = matched.c.chunk
    parents = func.jsonb_array_elements(matched.c.parents).table_valued(column("value", JSONB)).lateral("parent_values")
    parent = (
        select(parents.c.value["content"].astext.label("content"))
        .select_from(parents)
        .where(parents.c.value["parent_id"].astext == child["parent_id"].astext)
        .limit(1)
        .correlate(matched)
        .lateral("selected_parent")
    )
    body = func.coalesce(parent.c.content, child["parent_text"].astext, "")

    def integer(name):
        field = child[name].astext
        return cast(case((field.op("~")("^[0-9]{1,9}$"), field), else_=None), Integer)

    metadata = child.op("-")("content").op("-")("parent_text").op("-")("content_hash")
    resolved = (
        select(
            matched.c.document_id,
            matched.c.content_hash,
            metadata.label("metadata"),
            body.label("body"),
            func.char_length(body).label("length"),
            integer("parent_start").label("hit_start"),
            integer("parent_end").label("hit_end"),
        )
        .select_from(matched)
        .outerjoin(parent, true())
        .where(child.is_not(None))
        .cte("resolved_context")
        .prefix_with("MATERIALIZED")
    )
    left, right, length = resolved.c.hit_start, resolved.c.hit_end, resolved.c.length
    valid = and_(left >= 0, right > left, right <= length, right - left <= PARENT_WINDOW_CHARS)
    start = case(
        (length <= PARENT_WINDOW_CHARS, 0),
        (
            valid,
            func.least(
                func.greatest(0, left - cast(func.floor((PARENT_WINDOW_CHARS - (right - left)) / 2), Integer)),
                func.greatest(0, length - PARENT_WINDOW_CHARS),
            ),
        ),
        else_=None,
    )
    positioned = (
        select(
            resolved.c.document_id,
            resolved.c.content_hash,
            resolved.c.metadata,
            resolved.c.body,
            start.label("parent_context_start"),
        )
        .cte("positioned_context")
        .prefix_with("MATERIALIZED")
    )
    offset = positioned.c.parent_context_start
    context = case((offset.is_not(None), func.substr(positioned.c.body, offset + 1, PARENT_WINDOW_CHARS)), else_=None)
    return select(
        positioned.c.document_id,
        positioned.c.content_hash,
        positioned.c.metadata,
        context.label("parent_context"),
        offset,
    )


async def enrich_results(results, *, owner_id=None):
    async with retrieval_stage("context"):
        return await _enrich_results(results, owner_id=owner_id)


async def _enrich_results(results, *, owner_id=None):
    keys = list(
        dict.fromkeys(
            (uuid.UUID(r["document_id"]), hashlib.sha256(r["content"].encode()).hexdigest())
            for r in results
            if r.get("document_id")
        )
    )
    if not keys:
        return results
    async with AsyncSessionLocal() as session:
        records = (await session.execute(projection_statement(keys, owner_id))).all()
    metadata = {(str(row.document_id), row.content_hash): row for row in records}
    for result in results:
        if not result.get("document_id"):
            continue
        digest = hashlib.sha256(result["content"].encode()).hexdigest()
        record = metadata.get((str(uuid.UUID(result["document_id"])), digest))
        if record:
            result["chunk_metadata"] = {
                **(result.get("chunk_metadata") or {}),
                **record.metadata,
                "retrieved_content_sha256": digest,
            }
            if record.parent_context:
                result["parent_context"] = record.parent_context
                result["chunk_metadata"]["parent_context_start"] = record.parent_context_start
    return results


def parent_window(parent, chunk, limit=2400):
    """Legacy reference implementation; projection uses the same window bounds."""
    if not parent:
        return None
    if len(parent) <= limit:
        return parent
    left, right = chunk.get("parent_start"), chunk.get("parent_end")
    if not isinstance(left, int) or not isinstance(right, int):
        return chunk["content"]
    if not 0 <= left < right <= len(parent) or right - left > limit:
        return None
    start = max(0, left - (limit - (right - left)) // 2)
    start = min(start, max(0, len(parent) - limit))
    return parent[start : start + limit]
