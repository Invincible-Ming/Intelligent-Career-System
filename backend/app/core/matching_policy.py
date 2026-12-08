"""Narrow product rules applied before and after model review."""

from __future__ import annotations

import re
from typing import Any

from app.core.evidence import build_report_claims, normalized_quote

UNVERIFIED_SUMMARY = "匹配报告已生成，自动校验未完成，结果暂未经完整复核。"

_AVAILABILITY_TOPIC = re.compile(r"连续.{0,8}实习|到岗|可实习|实习安排|每周.{0,8}天")
_CONFIRMATION_ONLY = re.compile(r"需(?:要)?(?:确认|核实|沟通)|待(?:确认|核实|沟通)|未(?:说明|明确|提及|体现)|尚未明确")
_EXPLICIT_CONFLICT = re.compile(r"明确.{0,8}(?:不满足|不符合)|只能|仅能|无法|冲突|不接受|不足")
_PAST_EXPERIENCE = re.compile(r"既往|过往|累计|经验年限|实习经验|工作经验")
_EXPLICIT_AVAILABILITY = re.compile(
    r"(?:可|能|只能|仅能|计划|承诺|保证|最多|至少).{0,10}(?:连续)?(?:实习|到岗).{0,8}"
    r"(?:[0-9一二两三四五六七八九十]+\s*(?:个?月|周|天))"
    r"|每周.{0,8}(?:到岗|实习).{0,6}(?:[0-9一二两三四五六七八九十]+\s*天)"
    r"|(?:入职|到岗)(?:日期|时间)\s*[:：]\s*\d"
)
_STUDY_CONFLICT_TOPIC = re.compile(r"(?:在读|硕士|研究生|学业|课程).{0,24}(?:实习|兼顾|影响|冲突|全职)|(?:全职|实习).{0,24}(?:影响学业|学业冲突|在读)")
_RESUME_STUDY_CONFLICT = re.compile(r"全职.{0,12}(?:影响学业|冲突)|学业冲突|无法兼顾")
_EXPLICIT_STUDY_CONSTRAINT = re.compile(r"明确.{0,8}(?:不满足|不符合)|只能|仅能|无法到岗|不能全职")
_FUTURE_ERROR_RISK = re.compile(
    r"(?:未来经历|尚未发生|时间超前|时间错误|时间笔误).{0,30}(20\d{2})"
    r"|(20\d{2}).{0,20}(?:未来经历|尚未发生|时间超前|时间错误|时间笔误)"
)
_MISSING_TITLE_RISK = re.compile(r"(?:缺少|未提供|缺失|未注明).{0,8}(?:岗位名称|职位名称|目标岗位)")


def apply_match_policies(
    report: dict[str, Any], *, resume_text: str, jd_text: str, assessment_date: str | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Move uncertain future availability reminders and strip deterministic false-positive risks."""
    has_explicit_availability = bool(_EXPLICIT_AVAILABILITY.search(resume_text))
    has_study_conflict = bool(_RESUME_STUDY_CONFLICT.search(resume_text))
    current_year = int(assessment_date[:4]) if assessment_date and len(assessment_date) >= 4 and assessment_date[:4].isdigit() else None

    risks = report.get("risks", [])
    kept = []
    moved_availability = []
    corrections: list[str] = []
    removed_study = False
    removed_future = False
    removed_title = False

    for risk in risks:
        if (
            not has_explicit_availability
            and _AVAILABILITY_TOPIC.search(risk)
            and _CONFIRMATION_ONLY.search(risk)
            and not _EXPLICIT_CONFLICT.search(risk)
            and not _PAST_EXPERIENCE.search(risk)
        ):
            moved_availability.append(risk)
            continue
        if not has_study_conflict and _STUDY_CONFLICT_TOPIC.search(risk) and not _EXPLICIT_STUDY_CONSTRAINT.search(risk):
            removed_study = True
            continue
        if _MISSING_TITLE_RISK.search(risk):
            removed_title = True
            continue
        future_match = _FUTURE_ERROR_RISK.search(risk) if current_year is not None else None
        if future_match:
            years = [int(y) for y in re.findall(r"\b(20\d{2})\b", risk)]
            if years and all(year <= current_year for year in years):
                removed_future = True
                continue
        kept.append(risk)

    if not moved_availability and not removed_study and not removed_future and not removed_title:
        return report, []

    result = dict(report)
    result["risks"] = kept
    if moved_availability:
        suggestions = list(report.get("suggestions", []))
        # Keep one ordinary HR reminder only when the JD actually mentions arrangements.
        if _AVAILABILITY_TOPIC.search(jd_text) and not any(_AVAILABILITY_TOPIC.search(item) for item in suggestions):
            suggestions.append("面试时可与 HR 沟通到岗时间和实习安排。")
        result["suggestions"] = suggestions
        corrections.append("到岗安排未说明，已按待沟通事项处理。")
    if removed_study:
        corrections.append("简历未提全职或学业冲突，已移除无依据学业冲突风险。")
    if removed_future:
        corrections.append("已核对可信日期，移除误判的未来经历风险。")
    if removed_title:
        corrections.append("岗位名称非任职门槛，已移除缺岗位名称风险。")
    return result, corrections


def unresolved_report_issues(issues: list[dict[str, Any]], report: dict[str, Any]) -> list[dict[str, Any]]:
    """Track known offending claims still present; a changed claim remains unverified, not proven correct."""
    claims = build_report_claims(report)
    remaining = []
    for issue in issues:
        field = str(issue.get("field", "")).split("[", 1)[0].split(".", 1)[0]
        quote = normalized_quote(str(issue.get("claim", "")))
        candidates = [claim for claim in claims.values() if claim.field == field]
        if not quote or field not in {"scores", "matched_skills", "missing_skills", "strengths", "risks", "suggestions"}:
            remaining.append(issue)
        elif any(quote in normalized_quote(claim.text) for claim in candidates):
            remaining.append(issue)
    return remaining


def can_continue_unverified(report: dict[str, Any]) -> bool:
    review = report.get("verification") or {}
    if review.get("status") not in {"timeout", "service_error", "correction_unverified"}:
        return False
    return not unresolved_report_issues(review.get("issues") or [], report)
