"""Deterministic claim/source verification and targeted context pruning; no graph, DB or model calls."""
from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from app.core.evidence import (
    EvidenceSpan,
    ReportClaim,
    build_evidence_sources,
    build_report_claims,
    contradicted_absence_locations,
    normalized_quote,
    source_keyword_locations,
)
from app.core.schemas import VerificationResult

if TYPE_CHECKING:
    from app.agents.workflow import CareerState

_TECH_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z][A-Za-z0-9_+#.-]{1,40})(?![A-Za-z0-9_])")
_STOP_TECH_TOKENS = frozenset({
    "ai", "api", "cv", "hr", "id", "jd", "no", "ok", "vs", "skill", "experience", "responsibility",
    "education", "bonus", "none", "null", "true", "false",
})
_METRIC_RE = re.compile(
    r"\b\d+(?:\.\d+)?\s*(?:%|％|倍|万|千|亿|k|m|g|ms|s|秒|分钟|小时|qps|tps|gb|mb|年|个月|周|天)"
    r"|\d+(?:\.\d+)?%",
    re.IGNORECASE,
)
_YEAR_RE = re.compile(r"\b(20\d{2})\b")
_STRONG_PROFICIENCY_RE = re.compile(r"精通|资深|专家|熟练掌握|深入掌握|深入理解|架构级")
_WEAK_CONTEXT_RE = re.compile(r"赛|奖|杯|了解|入门|初学|基础|课程|选修")
_NEGATIVE_PHRASE_RE = re.compile(r"(?:缺少|缺乏|未(?:明确)?(?:提及|提到|体现|展示|说明|具备)|没有(?:提及|提到|体现)|不足)")
_TEMPORAL_FLAG_RE = re.compile(r"未来|时间冲突|笔误|未满|超前|尚未发生|年限不足")
_HARD_REQUIREMENT_RE = re.compile(r"硬性|门槛|不满足|不符合|无法胜任|学历.{0,8}(?:不符|不足|要求)")
_UNLIMITED_EDU_RE = re.compile(r"学历不限|不限学历")
_CHINESE_NUMS = str.maketrans("一二两三四五六七八九", "1223456789")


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


def _tech_tokens(text: str) -> list[str]:
    seen: list[str] = []
    for raw in _TECH_TOKEN_RE.findall(text or ""):
        token = raw.rstrip(".,;:!?")
        if len(token) < 2 or token.casefold() in _STOP_TECH_TOKENS:
            continue
        if token not in seen:
            seen.append(token)
    return seen


def _metric_unanchored(text: str, haystack: str) -> bool:
    norm_hay = normalized_quote(haystack).translate(_CHINESE_NUMS).casefold()
    norm_text = (text or "").translate(_CHINESE_NUMS)
    for match in _METRIC_RE.finditer(norm_text):
        token = normalized_quote(match.group(0)).casefold()
        digits_match = re.match(r"\d+(?:\.\d+)?", token)
        if not digits_match:
            continue
        number = digits_match.group(0)
        if token not in norm_hay and not re.search(rf"(?<!\d){re.escape(number)}(?!\d)", norm_hay):
            return True
    return False


def _proficiency_questionable(text: str, resume_text: str) -> bool:
    if not _STRONG_PROFICIENCY_RE.search(text):
        return False
    tokens = _tech_tokens(text)
    if not tokens:
        return True
    lower_resume = resume_text.casefold()
    for token in tokens:
        pattern = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(token.casefold()) + r"(?![A-Za-z0-9_])")
        hits = list(pattern.finditer(lower_resume))
        if not hits:
            return True
        strong_attested = False
        for hit in hits:
            window = lower_resume[max(0, hit.start() - 28):min(len(lower_resume), hit.end() + 28)]
            if _STRONG_PROFICIENCY_RE.search(window) and not _WEAK_CONTEXT_RE.search(window):
                strong_attested = True
                break
        if not strong_attested:
            return True
    return False


def _satisfied_any_siblings(resume_text: str, report_data: dict[str, Any], job_data: dict[str, Any]) -> set[str]:
    matched_text = " ".join(str(x) for x in report_data.get("matched_skills", []))
    combined_resume = resume_text + "\n" + matched_text
    norm_resume = normalized_quote(combined_resume).casefold()
    all_required: set[str] = set()
    siblings: set[str] = set()
    groups = job_data.get("skill_requirements") or []
    for group in groups:
        if not isinstance(group, dict):
            continue
        skills = [str(item).strip() for item in (group.get("skills") or []) if str(item).strip()]
        if group.get("mode") == "all":
            all_required.update(skill.casefold() for skill in skills)
    for group in groups:
        if not isinstance(group, dict) or group.get("mode") != "any":
            continue
        skills = [str(item).strip() for item in (group.get("skills") or []) if str(item).strip()]
        if any(normalized_quote(skill).casefold() in norm_resume for skill in skills):
            for skill in skills:
                if skill.casefold() not in all_required and normalized_quote(skill).casefold() not in norm_resume:
                    siblings.add(skill.casefold())
    return siblings


def deterministic_verify_scan(
    report_data: dict[str, Any],
    *,
    resume_text: str,
    jd_text: str,
    resume_data: dict[str, Any],
    job_data: dict[str, Any],
    assessment_date: str,
    sources: dict[str, EvidenceSpan],
    claims: dict[str, ReportClaim],
) -> tuple[list[str], dict[str, list[str]]]:
    """Identify claims needing targeted semantic review; clean reports need 0 LLM calls."""
    all_keywords: list[str] = list(resume_data.get("skills") or [])
    for claim in claims.values():
        for token in _tech_tokens(claim.text):
            if token not in all_keywords:
                all_keywords.append(token)
    keyword_locations = source_keyword_locations(sources, all_keywords)
    resume_norm = normalized_quote(resume_text).casefold()
    both_text = f"{resume_text}\n{jd_text}"
    current_year = int(assessment_date[:4]) if len(assessment_date) >= 4 and assessment_date[:4].isdigit() else None
    any_siblings = _satisfied_any_siblings(resume_text, report_data, job_data)
    jd_unlimited_edu = bool(_UNLIMITED_EDU_RE.search(jd_text))

    suspicious_ids: list[str] = []
    for claim_id, claim in claims.items():
        field, text = claim.field, claim.text
        tokens = _tech_tokens(text)

        if field == "scores":
            dim, _, raw_val = text.partition(":")
            try:
                score_val = float(raw_val.strip())
            except ValueError:
                continue
            if dim.strip() == "education" and jd_unlimited_edu and score_val < 90:
                suspicious_ids.append(claim_id)
            elif dim.strip() in {"skill", "experience", "responsibility", "education"} and score_val < 40:
                suspicious_ids.append(claim_id)
            continue

        if field in ("matched_skills", "strengths"):
            if _metric_unanchored(text, resume_text):
                suspicious_ids.append(claim_id)
                continue
            if _proficiency_questionable(text, resume_text):
                suspicious_ids.append(claim_id)
                continue
            if field == "matched_skills" and tokens and not any(
                token in keyword_locations or normalized_quote(token).casefold() in resume_norm
                for token in tokens
            ):
                suspicious_ids.append(claim_id)
                continue

        elif field in ("missing_skills", "risks"):
            if contradicted_absence_locations(text, sources):
                suspicious_ids.append(claim_id)
                continue
            if _NEGATIVE_PHRASE_RE.search(text) and any(token in keyword_locations for token in tokens):
                suspicious_ids.append(claim_id)
                continue
            if any_siblings and any(token.casefold() in any_siblings for token in tokens):
                suspicious_ids.append(claim_id)
                continue
            if _metric_unanchored(text, both_text):
                suspicious_ids.append(claim_id)
                continue
            if field == "risks":
                if current_year is not None and any(int(y) > current_year for y in _YEAR_RE.findall(text)):
                    suspicious_ids.append(claim_id)
                    continue
                if _TEMPORAL_FLAG_RE.search(text) or _HARD_REQUIREMENT_RE.search(text):
                    suspicious_ids.append(claim_id)
                    continue

        elif field == "suggestions":
            if _metric_unanchored(text, both_text):
                suspicious_ids.append(claim_id)
                continue

    return suspicious_ids, keyword_locations


def select_relevant_verify_sources(
    sources: dict[str, EvidenceSpan],
    claims: dict[str, ReportClaim],
    suspicious_ids: list[str],
    keyword_locations: dict[str, list[str]],
    *,
    max_spans: int = 24,
) -> tuple[dict[str, list[dict[str, str]]], dict[str, list[str]]]:
    """Slice source spans down to lines relevant to suspicious claims and their neighbors."""
    resume_keys = [k for k, v in sources.items() if v.source == "resume"]
    jd_keys = [k for k, v in sources.items() if v.source == "jd"]

    suspicious_texts = [claims[cid].text for cid in suspicious_ids if cid in claims]
    relevant_tokens = []
    relevant_numbers = set()
    cjk_phrases = set()
    for text in suspicious_texts:
        for tok in _tech_tokens(text):
            if tok not in relevant_tokens:
                relevant_tokens.append(tok)
        for num in re.findall(r"\d+(?:\.\d+)?", text.translate(_CHINESE_NUMS)):
            relevant_numbers.add(num)
        for seq in re.findall(r"[\u4e00-\u9fff]{2,}", text):
            for i in range(max(1, len(seq) - 1)):
                piece = seq[i:i + 2]
                if len(piece) == 2 and piece not in {"可以", "建议", "经验", "技能", "项目", "要求", "相关", "能力", "缺失"}:
                    cjk_phrases.add(piece)

    trimmed_locations = {
        tok: locs for tok, locs in keyword_locations.items()
        if any(tok.casefold() == rt.casefold() for rt in relevant_tokens)
    }

    selected_ids: set[str] = set()
    for locs in trimmed_locations.values():
        selected_ids.update(locs)

    def add_neighbors(keys: list[str]) -> None:
        idx_map = {k: i for i, k in enumerate(keys)}
        base = [k for k in selected_ids if k in idx_map]
        for k in base:
            idx = idx_map[k]
            for nb in (idx - 1, idx + 1):
                if 0 <= nb < len(keys):
                    selected_ids.add(keys[nb])

    for sid, span in sources.items():
        hay = span.text.casefold()
        if any(tok.casefold() in hay for tok in relevant_tokens):
            selected_ids.add(sid)
        elif relevant_numbers and any(num in hay for num in relevant_numbers):
            selected_ids.add(sid)
        elif cjk_phrases and sum(1 for phrase in cjk_phrases if phrase in hay) >= 2:
            selected_ids.add(sid)

    add_neighbors(resume_keys)
    add_neighbors(jd_keys)

    if not any(sources[sid].source == "resume" for sid in selected_ids if sid in sources):
        selected_ids.update(resume_keys[:3])
    if not any(sources[sid].source == "jd" for sid in selected_ids if sid in sources):
        selected_ids.update(jd_keys[:3])

    payload: dict[str, list[dict[str, str]]] = {"resume": [], "jd": []}
    for sid, span in sources.items():
        if sid not in selected_ids:
            continue
        if len(payload[span.source]) >= max_spans:
            continue
        payload[span.source].append({"id": sid, "text": span.text})
    return payload, trimmed_locations
