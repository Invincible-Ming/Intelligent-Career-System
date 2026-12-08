"""Numbered resume and answer excerpts used by the resume tailoring audit."""
import re

from pydantic import Field

from app.skills.contracts import IssueCode, Source, Strict, has_material

PASSAGE_LIMIT = 600
_BOUNDARY = re.compile(r'\r?\n(?:[ \t]*\r?\n)+|\r?\n\.\.\.\r?\n|\r?\n(?=[ \t]*(?:[-*+] |[0-9]+[.)] |#{1,6} ))')


class ParagraphAnchor(Strict):
    answer_id: str = Field(min_length=1, max_length=20)
    resume_id: str = Field(min_length=1, max_length=20)


class ResumeAudit(Strict):
    material_sufficient: bool
    issues: list[IssueCode] = Field(max_length=8)
    evidence: list[ParagraphAnchor] = Field(max_length=6)


def _passages(text):
    for block in _BOUNDARY.split(text):
        block = block.strip()
        while len(block) > PASSAGE_LIMIT:
            window = block[:PASSAGE_LIMIT]
            end = max(window.rfind(separator) + 1 for separator in ('\n', '。', '；', '！', '？'))
            if end < PASSAGE_LIMIT // 2:
                end = PASSAGE_LIMIT
            yield block[:end].strip()
            block = block[end:].strip()
        if block:
            yield block


def resume_paragraphs(sources: list[Source]):
    user_sources = [source for source in sources if source.kind == 'user_statement']
    resume_sources = [source for source in user_sources if source.id.startswith(('document:', 'slice:'))]
    if not resume_sources:
        # Directly pasted experience remains usable when no readable resume was supplied.
        resume_sources = [source for source in user_sources
                          if source.id.startswith('message:') and has_material([source])]
    passages = ((source, part) for source in resume_sources for part in _passages(source.text))
    return {f'R{number}': passage for number, passage in enumerate(passages, start=1)}


def answer_paragraphs(content):
    return {f'A{number}': part for number, part in enumerate(_passages(content), start=1)}


def resolve_resume_anchors(content, audit, sources, *, diagnostics=None):
    resume = resume_paragraphs(sources)
    answer = answer_paragraphs(content)
    proofs, failures = [], []
    for index, anchor in enumerate(audit.evidence, start=1):
        passage = resume.get(anchor.resume_id)
        claim = answer.get(anchor.answer_id)
        if passage is None or claim is None:
            invalid = []
            if passage is None:
                invalid.append('简历段落编号不在本轮材料中')
            if claim is None:
                invalid.append('回答段落编号不在本轮初稿中')
            failures.append(f'第 {index} 项：' + '、'.join(invalid))
            continue
        source, quote = passage
        proof = {'claim': claim, 'source_id': source.id, 'source_label': source.label,
                 'quote': quote, 'paragraph_id': anchor.resume_id, 'answer_id': anchor.answer_id,
                 'truncated': source.truncated}
        if proof not in proofs:
            proofs.append(proof)
    if not audit.evidence:
        failures.append('核对模型没有选择可校验的简历段落')
    if diagnostics is not None:
        diagnostics.extend(failures)
    return (['invalid_quote'] if failures else []), proofs
