"""Company/role display names from owned source records; no model calls or writes."""
from __future__ import annotations

import re
import uuid
from pathlib import Path

from sqlalchemy import func, select

from app.core.models import AgentRun, Document, DocumentParse


def _identifier(value):
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return None


def _name(value):
    if not isinstance(value, str):
        return ""
    value = " ".join(value.strip().strip('*#').split())[:100]
    return "" if value.casefold() in {"", "目标岗位", "未提供岗位名称", "未提供", "未知", "未注明公司", "none", "null", "n/a"} else value


def _field(text, labels):
    match = re.search(r"(?im)^\s*(?:#{1,6}\s*)?(?:\*\*)?(?:" + labels
                      + r")(?:\*\*)?\s*[:：]\s*(?:\*\*)?([^\r\n]{1,120})", text[:4000])
    return _name(match.group(1)) if match else ""


def display_name(*, company="", role="", text="", filename=""):
    company = (_field(text, r"公司名称|企业名称|招聘公司|公司|company(?: name)?")
               or _name(company))
    role = _field(text, r"岗位名称|职位名称|招聘岗位|应聘岗位|job title") or _name(role)
    if not company:
        # A filename may identify an employer explicitly; never use resume employers.
        stem = Path(filename).stem
        match = re.match(r"([^\s/\\]{2,80}?(?:股份有限公司|有限责任公司|有限公司|集团|事务所))", stem)
        if match:
            company = _name(match.group(1))
    return f"{company or '未注明公司'} · {role or '目标岗位'}"


def _report(result):
    result = result if isinstance(result, dict) else {}
    return result.get("current_report") or result.get("report") or result


def report_field(*path):
    """Extract a small JSON value in PostgreSQL, without transferring reports."""
    return func.coalesce(*(AgentRun.result_data[prefix + path] for prefix in
                           (("current_report",), ("report",), ())))


def title_columns():
    """Only the fields required for batch labels; never full inputs/reports."""
    return [AgentRun.id, AgentRun.owner_id, AgentRun.task_type,
        func.jsonb_build_object("match_run_id", AgentRun.input_data["match_run_id"],
            "jd_document_id", AgentRun.input_data["jd_document_id"],
            "jd_text", func.left(AgentRun.input_data["jd_text"].astext, 4000)).label("input_data"),
        func.jsonb_build_object("job_analysis", func.jsonb_build_object(
            "company_name", report_field("job_analysis", "company_name"),
            "job_title", report_field("job_analysis", "job_title")),
            "job_title", AgentRun.result_data["job_title"],
            "target_role", AgentRun.result_data["target_role"]).label("result_data")]


async def run_display_titles(session, owner_id, runs):
    """Resolve a batch through plan → match → JD, always retaining owner predicates."""
    runs = list(runs)
    known = {row.id: row for row in runs if row.owner_id == owner_id}
    parents = {_identifier((row.input_data or {}).get("match_run_id"))
               for row in known.values() if row.task_type in ("interview", "learning_plan")}
    missing = parents - {None} - known.keys()
    if missing:
        rows = (await session.execute(select(*title_columns()).where(
            AgentRun.owner_id == owner_id, AgentRun.task_type == "match", AgentRun.id.in_(missing)))).all()
        known.update({row.id: row for row in rows})
    sources = {row.id: (known.get(_identifier((row.input_data or {}).get("match_run_id"))) or row)
               for row in runs if row.owner_id == owner_id}
    document_ids = {_identifier((row.input_data or {}).get("jd_document_id")) for row in sources.values()} - {None}
    documents = {}
    if document_ids:
        rows = (await session.execute(select(Document.id, Document.filename,
                                             func.left(DocumentParse.text, 4000)).outerjoin(
            DocumentParse, DocumentParse.document_id == Document.id).where(
            Document.owner_id == owner_id, Document.document_type == "job_description",
            Document.id.in_(document_ids)))).all()
        documents = {identifier: (filename, text or "") for identifier, filename, text in rows}
    titles = {}
    for row in runs:
        if row.id not in sources:
            continue
        source = sources[row.id]
        report = _report(source.result_data)
        job = report.get("job_analysis") or {}
        result = row.result_data or {}
        filename, text = documents.get(_identifier((source.input_data or {}).get("jd_document_id")), ("", ""))
        text = text or str((source.input_data or {}).get("jd_text") or "")[:4000]
        titles[row.id] = display_name(company=job.get("company_name"),
            role=job.get("job_title") or result.get("job_title") or result.get("target_role"),
            text=text, filename=filename)
    return titles
