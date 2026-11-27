"""Deterministic claim/source verification; no graph, database or model calls."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.core.evidence import (
    EvidenceSpan,
    ReportClaim,
    build_evidence_sources,
    build_report_claims,
    contradicted_absence_locations,
    normalized_quote,
)
from app.core.schemas import VerificationResult

if TYPE_CHECKING:
    from app.agents.workflow import CareerState

def _report_without_verification(report: dict[str, Any]) -> dict[str, Any]:
    """校验系统状态不作为下一轮的候选人事实或匹配风险。兼容旧报告。"""
    result = {key: value for key, value in report.items() if key != "verification"}
    result["risks"] = [
        risk for risk in result.get("risks", [])
        if not str(risk).startswith(("需人工复核：", "自动校验提示（人工已确认）："))
    ]
    return result


class VerificationEvidenceError(ValueError):
    """An issue's claimed quotation cannot be verified against its designated source."""

    def __init__(self, fields: list[dict[str, Any]]):
        self.fields = fields
        super().__init__("校验引文来源检查未通过")


def _check_verification_evidence(
    result: VerificationResult, state: CareerState, sources: dict[str, EvidenceSpan] | None = None,
    claims: dict[str, ReportClaim] | None = None,
) -> None:
    """Resolve server-issued references, or verify exact quotations from legacy responses."""
    if sources is None:
        sources = build_evidence_sources(state.get("resume_text", ""), state.get("jd_text", ""))
    if claims is None:
        claims = build_report_claims(state.get("match_report", {}))
    errors = []
    for index, issue in enumerate(result.issues):
        report_field = issue.field.split("[", 1)[0].split(".", 1)[0]
        claim = claims.get(issue.claim_id) if issue.claim_id else None
        if issue.claim_id:
            if claim is None:
                errors.append({"field": ["issues", index, "claim_id"], "type": "unknown_report_id"})
            else:
                # A valid server-issued ID already determines the field and original sentence.
                issue.field = claim.field
                issue.claim = claim.text[:160]
        elif not any(
            item.field == report_field and normalized_quote(issue.claim) in normalized_quote(item.text)
            for item in claims.values()
        ):
            errors.append({"field": ["issues", index, "claim"], "type": "claim_not_in_current_report"})
        field = ["issues", index, "evidence_id"]
        if issue.evidence_id is not None:
            span = sources.get(issue.evidence_id)
            if span is None:
                errors.append({"field": field, "type": "unknown_source_id"})
            else:
                # The server's original span is authoritative; do not require the model to copy it a second time.
                issue.source = span.source
                issue.evidence = span.text
        else:
            # Keep verified legacy output readable; no fuzzy acceptance of paraphrased evidence.
            original = state.get("resume_text" if issue.source == "resume" else "jd_text", "")[:30000]
            if issue.evidence:
                if normalized_quote(issue.evidence) not in normalized_quote(original):
                    errors.append({"field": ["issues", index, "evidence"], "type": "quote_mismatch"})
            elif issue.kind != "unsupported_claim":
                errors.append({"field": field, "type": "missing_source_id"})
        if issue.kind == "unsupported_claim" and issue.source == "resume":
            locations = contradicted_absence_locations(issue.problem, sources)
            if locations:
                errors.append({
                    "field": ["issues", index, "problem"], "type": "source_keyword_is_present",
                    "source_ids": locations,
                })
    if errors:
        raise VerificationEvidenceError(errors)


