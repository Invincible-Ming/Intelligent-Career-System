"""Preview pasted text with the same parser and chunk settings as uploads."""
import re

from app.core.config import settings
from app.core.schemas import PastedDocumentCreate
from app.services.document_chunking import build_chunk_layout
from app.services.document_pipeline import ParseGuard, parse_non_pdf
from app.services.document_service import document_chunk_options, job_description_markdown

_JOB_SECTIONS = re.compile(
    r"^(岗位职责|工作职责|职位描述|岗位要求|任职要求|任职资格|Responsibilities|Qualifications)\s*(?:[:：]|$)",
    re.I,
)
_RESUME_SECTIONS = re.compile(
    r"^(教育背景|教育经历|工作经历|实习经历|项目经历|专业技能|个人信息|Education|Work Experience|Projects)"
    r"\s*(?:[:：]|$)",
    re.I,
)
_TITLES = {"knowledge": "知识资料", "job_description": "岗位描述", "resume": "个人简历"}


def infer_document_type(lines):
    job_sections = {match[1].casefold() for line in lines if (match := _JOB_SECTIONS.match(line))}
    resume_sections = {match[1].casefold() for line in lines if (match := _RESUME_SECTIONS.match(line))}
    first_line = lines[0].casefold()
    if first_line in {"个人简历", "简历", "resume", "curriculum vitae"} or (
        len(resume_sections) >= 2 and len(job_sections) < 2
    ):
        return "resume"
    if first_line in {"岗位描述", "招聘简章", "job description"} or (
        len(job_sections) >= 2 and len(resume_sections) < 2
    ):
        return "job_description"
    return "knowledge"


def prepare_paste(request: PastedDocumentCreate) -> tuple[str, str, str]:
    lines = [line.strip().lstrip("# ") for line in request.content.splitlines() if line.strip()]
    document_type = request.document_type or infer_document_type(lines)
    title = request.title
    text = request.content + "\n"
    if document_type == "job_description":
        title = title or " - ".join(value for value in (request.company_name, request.job_title) if value)
        if request.company_name or request.job_title:
            text = job_description_markdown(request.content, request.company_name, request.job_title)
    stem = re.sub(r'[/\\<>:"|?*\x00-\x1f\x7f]', "-", title or lines[0][:48]).strip(" .")[:160].strip(" .")
    if stem.lower().endswith(".md"):
        stem = stem[:-3].rstrip(" .")
    return document_type, (stem or _TITLES[document_type]) + ".md", text


def preview_paste(request: PastedDocumentCreate):
    document_type, filename, text = prepare_paste(request)
    blocks = parse_non_pdf(text.encode("utf-8"), ".md", ParseGuard(settings.MAX_PARSED_DOCUMENT_CHARS, lambda: None))
    chunks = build_chunk_layout(blocks, **document_chunk_options(document_type, ".md")).chunks
    if not chunks:
        raise ValueError("资料中没有可切分的正文")
    if len(chunks) > settings.MAX_CHUNKS_PER_DOCUMENT:
        raise ValueError("文档分块数量超限，请拆分资料")
    return {"document_type": document_type, "filename": filename, "chunks": [
        {"content": chunk["content"], "section_title": chunk.get("section_title", "")} for chunk in chunks
    ]}
