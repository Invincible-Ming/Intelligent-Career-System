"""Typed, structure-first chunking. Parents are stored once, children hold references."""
from __future__ import annotations

import hashlib
import json
import re
from collections import deque
from dataclasses import dataclass, replace

from app.services.document_pipeline import is_heading

CHUNKING_VERSION = "typed-structure-v1"


@dataclass
class ChunkLayout:
    chunks: list[dict]
    parents: list[dict]
    config: dict


def compact_parent_storage(chunks: list[dict], parents: list[dict] | None = None):
    """Losslessly compact old inline parents without changing indexed child content."""
    saved = {str(parent["parent_id"]): dict(parent) for parent in (parents or [])}
    cleaned, changed = [], False
    for child in chunks:
        parent = child.get("parent_text")
        if not isinstance(parent, str):
            cleaned.append(dict(child))
            continue
        identifier = str(child.get("parent_id", hashlib.sha256(parent.encode()).hexdigest()))
        if identifier in saved and saved[identifier]["content"] != parent:
            identifier += ":" + hashlib.sha256(parent.encode()).hexdigest()
        saved.setdefault(identifier, {"parent_id": identifier, "content": parent,
                                      "section_title": child.get("section_title", "")})
        cleaned.append({**{key: value for key, value in child.items() if key != "parent_text"},
                        "parent_id": identifier})
        changed = True
    return cleaned, list(saved.values()), changed


def chunking_config(size=800, overlap=100, *, document_type="knowledge", extension=""):
    if size < 64 or not 0 <= overlap < size:
        raise ValueError("要求 size >= 64 且 0 <= overlap < size")
    if document_type not in {"knowledge", "resume", "job_description"}:
        raise ValueError("不支持的文档类别")
    config = {"version": CHUNKING_VERSION, "size": size, "overlap": overlap,
              "document_type": document_type, "extension": extension.lower()}
    config["fingerprint"] = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
    return config


def _marker(text, document_type):
    text = text.strip()
    if is_heading(text):
        return True
    if not text or len(text) > 100:
        return False
    if document_type == "resume":
        return bool(re.match(r"^(?:项目|实习|工作)[一二三四五六七八九十\d]+[：:、.\s]", text)
                    or re.search(r"20\d{2}[./年-]\d{1,2}.*(?:至|[—–~～]).*(?:20\d{2}|至今)", text))
    if document_type == "job_description":
        return bool(re.match(r"^(?:必备条件|必须具备|基本要求|优先条件|优先考虑|任职资格|任职条件|"
                             r"职位要求|岗位描述|招聘要求|职责描述|Qualifications|Responsibilities|"
                             r"Must\s+have|Nice\s+to\s+have)[：:\s]*$", text, re.I))
    return False


def _is_table(text):
    lines = text.strip().splitlines()
    return len(lines) >= 2 and "|" in lines[0] and bool(re.fullmatch(r"\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*", lines[1]))


def _normalize(blocks, document_type):
    normalized = []
    active, source = "", ""
    for block in blocks:
        if not block.text.strip():
            continue
        if block.section and block.section != source:
            source = active = block.section
        if block.kind == "record" or _is_table(block.text):
            normalized.append(replace(block, section=active, kind="record"))
            continue
        if block.kind == "markdown":
            normalized.append(replace(block, section=active))
            continue
        buffer = []
        for line in block.text.splitlines():
            if block.kind == "heading" or _marker(line, document_type):
                if buffer:
                    normalized.append(replace(block, text="\n".join(buffer), section=active))
                    buffer = []
                active = line.strip("# ")
                normalized.append(replace(block, text=line.strip(), section=active, kind="heading"))
            else:
                buffer.append(line)
        if buffer and "\n".join(buffer).strip():
            normalized.append(replace(block, text="\n".join(buffer), section=active))
    return normalized


def recursive_spans(text: str, size: int, overlap: int = 0) -> list[tuple[int, int]]:
    """Paragraph -> line -> sentence -> space -> character; retain source offsets."""
    if size < 1 or not 0 <= overlap < size:
        raise ValueError("要求 size > overlap >= 0")
    separators = (r"\n[ \t]*\n", r"\n", r"(?<=[。！？!?；;])|(?<=[.!?])(?=\s)", r"[ \t]+")

    def split(start, end, tier):
        if end - start <= size:
            return [(start, end)] if end > start else []
        if tier == len(separators):
            return [(i, i + 1) for i in range(start, end)]
        cuts = [start + match.end() for match in re.finditer(separators[tier], text[start:end])]
        cuts = sorted({cut for cut in cuts if start < cut < end})
        if not cuts:
            return split(start, end, tier + 1)
        spans, left = [], start
        for right in [*cuts, end]:
            spans.extend(split(left, right, tier + 1))
            left = right
        return spans

    output, window = [], deque()

    def emit():
        left, right = window[0][0], window[-1][1]
        segment = text[left:right]
        left += len(segment) - len(segment.lstrip())
        right -= len(segment) - len(segment.rstrip())
        if right > left:
            output.append((left, right))

    for left, right in split(0, len(text), 0):
        if window and right - window[0][0] > size:
            emit()
            previous_end = window[-1][1]
            while window and (previous_end - window[0][0] > overlap or right - window[0][0] > size):
                window.popleft()
        window.append((left, right))
    if window:
        emit()
    return output


def _pieces(text, size, overlap, atomic):
    # Code fragments repeat their fence, without claiming each fragment is executable.
    fence = re.match(r"^(`{3,}|~{3,})([^\n]*)\n", text) if atomic else None
    if fence:
        opening = fence[0]
        closing = "\n" + fence[1]
        body_end = len(text)
        end_fence = re.search(r"\n" + re.escape(fence[1]) + r"\s*$", text)
        if end_fence:
            body_end = end_fence.start()
        if len(opening + closing) < size:
            body = text[fence.end():body_end]
            spans = recursive_spans(body, size - len(opening + closing), 0)
            return [(opening + body[a:b] + closing, a + fence.end(), b + fence.end()) for a, b in spans]
    # Keep Markdown table headers with every fragment, and do not merge unrelated rows.
    if atomic and _is_table(text):
        lines = text.splitlines(keepends=True)
        header = "".join(lines[:2])
        if len(header) < size // 2:
            body = "".join(lines[2:])
            spans = recursive_spans(body, size - len(header), 0)
            return [(header + body[a:b], a + len(header), b + len(header)) for a, b in spans]
    prefix = ""
    if atomic:
        question = next((line for line in text.splitlines()
                         if re.match(r"^(标准问题|问题|question)[：:]", line, re.I)), "")
        if question:
            prefix = (question + "\n")[:min(160, size // 3)]
        elif len(text) > size:
            first = text.splitlines()[0]
            if "|" in first and len(first) < size // 3:
                prefix = first + "\n"  # DOCX table column names on every long-row fragment.
            elif "：" in first:
                label = first.split("：", 1)[0] + "："
                if len(label) < size // 3:
                    prefix = label  # A long spreadsheet cell retains its field name.
    return [(prefix + text[a:b], a, b) for a, b in recursive_spans(
        text, size - len(prefix), 0 if atomic else min(overlap, size - len(prefix) - 1))]


def build_chunk_layout(blocks, size=800, overlap=100, *, document_type="knowledge", extension=""):
    config = chunking_config(size, overlap, document_type=document_type, extension=extension)
    blocks = _normalize(blocks, document_type)
    if extension.lower() == ".xlsx":
        strategy = "table_records"
    elif document_type == "resume":
        strategy = "resume_sections"
    elif document_type == "job_description":
        strategy = "job_sections"
    elif extension.lower() == ".md" or any(b.kind == "markdown" for b in blocks):
        strategy = "markdown_sections"
    elif any(b.section or b.kind == "heading" for b in blocks):
        strategy = "heading_sections"
    else:
        strategy = "recursive"
    config["strategy"] = strategy
    groups = []
    for block in blocks:
        atomic = block.kind == "record"
        heading = block.kind == "heading" or (block.kind == "markdown" and is_heading(block.text))
        if (not groups or heading or atomic or groups[-1][-1].kind == "record"
                or groups[-1][-1].section != block.section):
            groups.append([block])
        else:
            groups[-1].append(block)
    parents, chunks = [], []
    for index, group in enumerate(groups):
        text = "\n\n".join(block.text for block in group)
        parent_id = str(index)
        section = group[0].section
        parents.append({"parent_id": parent_id, "content": text, "section_title": section,
                        "kind": group[0].kind})
        prefix = (f"章节：{section}\n" if section else "")[:min(160, size // 3)]
        spans, offset = [], 0
        for block in group:
            spans.append((offset, offset + len(block.text), block.page))
            offset += len(block.text) + 2
        for body, left, right in _pieces(text, size - len(prefix), overlap, group[0].kind == "record"):
            content = prefix + body
            pages = [page for a, b, page in spans if page is not None and a < right and b > left]
            chunks.append({"content": content, "chunk_index": len(chunks),
                           "content_hash": hashlib.sha256(content.encode()).hexdigest(),
                           "parent_id": parent_id, "parent_start": left, "parent_end": right,
                           "section_title": section, "page_start": min(pages) if pages else None,
                           "page_end": max(pages) if pages else None,
                           "sheet": group[0].sheet, "row": group[0].row,
                           "strategy": strategy, "chunking_version": CHUNKING_VERSION})
    return ChunkLayout(chunks, parents, config)
