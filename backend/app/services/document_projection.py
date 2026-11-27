"""Small parse projections for consumers that only need the ordered chunk bodies."""

from sqlalchemy import cast, func
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH

from app.core.models import DocumentParse


def chunk_contents():
    # JSONPath preserves array order/duplicates without returning inline parents,
    # page metadata, the full extracted text, or layout blocks to Python.
    return func.jsonb_path_query_array(
        DocumentParse.chunks,
        cast("strict $[*].content", JSONPATH),
        type_=JSONB,
    )
