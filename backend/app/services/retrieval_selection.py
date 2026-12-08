"""Conservative overlap suppression within a document, preserving ranked order."""
import hashlib
import re


def chunk_identity(row):
    return {'document_id': str(row.get('document_id') or ''),
            'chunk_hash': hashlib.sha256(str(row.get('content') or '').encode()).hexdigest()}


_REFERENCE_HEADING = re.compile(
    r'#{1,6}\s*(?:参考资料|参考文献|参考来源|延伸阅读|references)\s*$', re.I,
)


def heading_only(content: str) -> bool:
    """Recognise structural Markdown, not short factual answers.

    Chunking may prepend a section breadcrumb. It is metadata, not evidence.
    Require explicit ATX/Setext syntax; prose, tables and fenced code survive.
    """
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    if lines and lines[0].startswith('章节：'):
        lines = lines[1:]
    if not lines:
        return True
    if len(lines) == 2 and re.fullmatch(r'(?:={3,}|-{3,})', lines[1]):
        return not lines[0].startswith(('```', '~~~', '|', '-', '*'))
    return all(re.fullmatch(r'#{1,6}\s+\S.*', line) for line in lines)


def reference_only(content: str) -> bool:
    """Exclude standalone bibliography/attribution sections that lack primary evidence."""
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    if lines and lines[0].startswith('章节：'):
        lines = lines[1:]
    if not lines or not _REFERENCE_HEADING.fullmatch(lines[0]):
        return False
    return not any(re.fullmatch(r'#{1,6}\s+\S.*', line) for line in lines[1:])


def evidence_candidates(results):
    """Remove empty, structural, or bibliography-only hits before thresholding."""
    return [
        row for row in results
        if not heading_only(text := str(row.get('content') or '')) and not reference_only(text)
    ]


def select_distinct(results, *, top_k, enabled=True, threshold=0.9):
    """Drop near copies, not merely chunks from the same article.

    Five-character shingles estimate shared text, not relevance or correctness.
    Only compare long snippets from the same nonempty document ID. Short snippets
    require an exact match; evidence from different documents remains separate.
    """
    selected, seen = [], []
    for row in results:
        if len(selected) >= top_k:
            break
        # No verified body belongs to a title-only or bibliography-only hit.
        # Do not consume a final slot: backfill from the remaining ranked pool.
        raw_text = str(row.get('content') or '')
        if heading_only(raw_text) or reference_only(raw_text):
            continue
        if not enabled:
            selected.append(row)
            continue
        text = re.sub(r'\s+', '', str(row.get('content') or ''))
        identifier = str(row.get('document_id') or '')
        grams = {text[i:i + 5] for i in range(len(text) - 4)} if len(text) >= 80 else set()
        duplicate = False
        for other_id, other_text, other_grams in seen:
            if not identifier or identifier != other_id:
                continue
            if text == other_text or (grams and other_grams and
                    len(grams & other_grams) / min(len(grams), len(other_grams)) >= threshold):
                duplicate = True
                break
        if not duplicate:
            selected.append(row)
            seen.append((identifier, text, grams))
    return selected
