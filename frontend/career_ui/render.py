"""视图展示组件。

报告与文档展示组件；文档预览仅在用户打开时读取后端保存的解析文本。
"""
from __future__ import annotations

from html import escape
from typing import Any

import streamlit as st

from career_ui.config import DOCUMENT_TYPE_NAMES
from career_ui.presentation import role_title
from career_ui.documents import (
    document_identity_label,
    document_name_marker,
    document_upload_time,
)
from career_ui.pager import dots_html


def page_header(title: str, description: str = "", *, eyebrow: str = "求职工作台") -> None:
    """Consistent page hierarchy; all dynamic labels remain plain text.

    Description is optional: when omitted the <p> is not rendered at all, so
    pages without a subtitle do not keep an empty paragraph and its margin.
    """
    eyebrow_html = f'<div class="page-eyebrow">{escape(eyebrow)}</div>' if eyebrow else ""
    description_html = f"<p>{escape(description)}</p>" if description else ""
    st.html(
        '<header class="page-heading">'
        f"{eyebrow_html}<h1>{escape(title)}</h1>{description_html}</header>"
    )


def empty_state(title: str, description: str) -> None:
    st.html(
        '<div class="empty-state">'
        '<svg viewBox="0 0 24 24" fill="none" aria-hidden="true">'
        '<path d="M7 3.75h7l3.75 3.75v12.75H6.25V3.75H7Z" stroke="currentColor" stroke-width="1.3"/>'
        '<path d="M13.5 4v4h4M9 12h6M9 15.5h4" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/>'
        f'</svg><h3>{escape(title)}</h3><p>{escape(description)}</p></div>'
    )


def match_stepper(stage: int) -> str:
    labels = ("选择资料", "分析匹配", "查看报告")
    return '<ol class="match-steps" aria-label="岗位匹配流程">' + ''.join(
        f'<li class="{"current" if number == stage else "done" if number < stage else ""}"'
        + (' aria-current="step"' if number == stage else '')
        + f'><span>{"✓" if number < stage else number}</span>{label}</li>'
        for number, label in enumerate(labels, 1)
    ) + '</ol>'


def account_identity(user: dict[str, Any]) -> None:
    username = str(user["username"])
    role = "管理员账户" if user.get("is_admin") else "个人账户"
    st.html(
        '<div class="account-identity">'
        f'<span class="account-avatar" aria-hidden="true">{escape(username[:1].upper())}</span>'
        f'<div><strong title="{escape(username, quote=True)}">{escape(username)}</strong><span>{role}</span></div></div>'
    )


def account_usage(usage: dict[str, Any] | None) -> None:
    if not usage:
        st.caption("调用次数暂时无法加载")
        return
    if usage.get("is_admin"):
        st.html('<div class="account-admin-note">调用次数不限<span>模型用量仍按积分结算</span></div>')
        return
    daily = usage["generation_daily"]
    minute = usage["generation_minute"]
    used, limit = int(daily["used"]), int(daily["limit"])
    percentage = min(used / limit, 1.0) * 100 if limit else 0.0
    st.html('<div class="account-usage-row"><span>今日生成</span>'
            f'<strong>{used}<small> / {limit}</small></strong></div>'
            '<div class="account-usage-track" role="progressbar" aria-label="今日生成次数" '
            f'aria-valuemin="0" aria-valuemax="100" aria-valuenow="{percentage}" '
            f'aria-valuetext="已使用 {used} 次，共 {limit} 次">'
            f'<span style="width:{percentage}%"></span></div>'
            '<div class="account-usage-note">'
            f'<span>剩余 {int(daily["remaining"])} 次</span><span>08:00 更新 · 北京时间</span></div>'
            '<div class="account-usage-row minute"><span>本分钟</span>'
            f'<strong>{int(minute["used"])}<small> / {int(minute["limit"])}</small></strong></div>')


def document_label(document: dict[str, Any]) -> str:
    document_type = document.get("document_type", "unknown")
    type_name = DOCUMENT_TYPE_NAMES.get(document_type, document_type)
    marker = document_name_marker(document)
    return (
        f"{document_identity_label(document)} · {type_name}"
        + (f" · {marker}" if marker else "")
    )


@st.dialog("文档预览", width="large")
def show_document_preview(document: dict[str, Any]) -> None:
    from career_ui.endpoints import APIError, get_document_preview

    try:
        preview = get_document_preview(str(document["id"]))
    except APIError as exc:
        st.warning(str(exc))
        return
    filename = escape(str(preview.get("filename") or document.get("filename") or "未命名文档"))
    upload_time = escape(document_upload_time(document))
    st.html(
        '<header class="document-preview-header">'
        f'<h3>{filename}</h3><p>{upload_time}</p>'
        '</header>'
    )
    if document.get('citation_excerpt'):
        st.html('<aside class="citation-preview-focus">'
                f'<strong>引用位置 · {escape(str(document.get("citation_location") or ""))}</strong>'
                f'<p>{escape(str(document["citation_excerpt"])[:800])}</p></aside>')
    if preview.get("truncated"):
        st.info("仅显示前部分内容")
    # Render untrusted document text literally; it must never become active HTML.
    content = escape(str(preview.get("content") or "暂无可预览内容"))
    st.html(
        '<article class="document-preview-body" tabindex="0" aria-label="文档正文">'
        f'{content}</article>'
    )


def open_job_editor(document_id: str) -> None:
    """弹窗不能在 run_every 的 fragment 里直接开：记下目标，交给页面顶层渲染。

    资料列表每 3 秒自动重跑，直接在 fragment 内打开弹窗会被下一次刷新销毁，
    点击保存时弹窗已不存在，请求根本不会发出（前端日志会报 fragment 不存在）。
    """
    st.session_state["job_editor_target"] = str(document_id)
    st.rerun(scope="app")   # 必须是整页重跑：只重跑 fragment 的话弹窗仍然不会出现


@st.dialog("编辑岗位信息", width="large")
def show_job_editor(document: dict[str, Any]) -> None:
    """与「粘贴岗位」表单保持同一版式：公司/岗位同一行，正文在下。"""
    from career_ui.api import security_options
    from career_ui.endpoints import APIError, get_document_preview, revise_job_description

    try:
        preview = get_document_preview(str(document["id"]))
    except APIError as exc:
        st.warning(str(exc))
        return
    if preview.get("truncated"):
        st.warning("这份岗位正文超过可编辑上限，请下载后重新上传，或改用「直接输入」粘贴。")
        return
    document_id = str(document["id"])
    stem = str(preview.get("filename") or "").rsplit(".", 1)[0]
    default_company, default_title = stem.split(" - ", 1) if " - " in stem else ("", stem)
    with st.form(f"job_revision_editor_{document_id}", border=False):
        company, role = st.columns(2)
        company_name = company.text_input("公司名称（选填）", value=default_company, max_chars=100,
                                          key=f"edit-jd-company-{document_id}", placeholder="例如：某某科技")
        job_title = role.text_input("岗位名称（选填）", value=default_title, max_chars=100,
                                    key=f"edit-jd-title-{document_id}",
                                    placeholder="例如：AI Agent 开发实习生")
        content = st.text_area("岗位要求", value=str(preview.get("content") or ""), height=340,
                               max_chars=security_options()["jd_max_input_chars"],
                               key=f"edit-jd-content-{document_id}",
                               placeholder="在这里修改岗位职责、任职要求、加分项等，保留原有换行…")
        submitted = st.form_submit_button("保存为新版本", type="primary", use_container_width=True)
    if not submitted:
        return
    if not content.strip():
        st.warning("请先填写岗位要求正文")
        return
    try:
        with st.spinner("正在保存新版本…"):
            result = revise_job_description(document_id, content,
                                            company_name=company_name.strip(),
                                            job_title=job_title.strip())
    except APIError as exc:
        st.error(str(exc))
        return
    saved = result.get("document") or {}
    if result.get("deduplicated"):
        st.toast("正文与已有版本相同，已复用那份文档")
    elif saved.get("status") == "ready":
        st.session_state["match_job_document_id"] = saved.get("id")
        st.toast("已保存为新版本，并自动选中")
    else:
        st.toast("已保存为新版本，解析完成后可在列表中选择")
    st.rerun()


def show_string_list(title: str, values: list[str] | None) -> None:
    st.markdown(f"#### {title}")
    if not values:
        st.caption("暂无")
        return
    for value in values:
        st.markdown(f"- {value}")


def show_tags(values):
    st.html('<div class="tag-list">' + ''.join(f'<span>{escape(str(value))}</span>' for value in values) + '</div>')


def show_match_report(report: dict[str, Any], *, actions=None, menu=None, on_rematch=None) -> None:
    """One overview card holds everything that describes the result.

    Score, dimensions, strengths, gaps and next steps belong together — split
    across separate cards they read as unrelated blocks. Corrections sit after
    the card because they describe how the report was produced, not the verdict.
    """
    slots_count = int(bool(on_rematch)) + int(bool(menu))
    if slots_count:
        heading, action_area = st.columns([7, 3], vertical_alignment="center")
    else:
        heading, action_area = st.container(), None
    heading.subheader("匹配结论")
    if action_area is not None:
        with action_area:
            # Buttons share the card's right edge, so the row aligns with the block below.
            slots = st.columns(slots_count, vertical_alignment="center")
            index = 0
            if on_rematch:
                with slots[index]:
                    on_rematch()
                index += 1
            if menu:
                with slots[index]:
                    menu()
    if report.get("assessment_date"):
        st.caption(f"评估日期：{report['assessment_date']}")

    with st.container(key="match_report_overview"):
        st.caption(role_title((report.get("job_analysis") or {}).get("job_title")))
        score_value = float(report.get("total_score", 0))
        level_value = str(report.get("match_level", "未知"))
        st.html(
            '<div class="match-score">'
            f'<div class="match-score-main"><strong>{score_value:.1f}</strong><span>分</span></div>'
            '<div class="match-score-side">'
            '<span class="match-score-label">综合加权匹配分</span>'
            f'<span class="match-level">{escape(level_value)}</span>'
            '</div></div>'
        )

        verification = report.get("verification")
        verification = verification if isinstance(verification, dict) else {}
        status = verification.get("status")
        if verification:
            summary = verification.get("summary") or "请核对当前报告。"
            if status == "correction_unverified":
                summary = "已生成修正版，但自动校验请求已用完，最新修正版尚未完成复核。"
            if verification.get("nonblocking"):
                tone, glyph, summary = "warn", "!", "报告已生成，自动校验未完成，结果暂未经完整复核。"
            elif status == "passed":
                tone, glyph = "ok", "✓"
            elif status == "manual_accepted":
                tone, glyph, summary = "ok", "✓", f"人工确认 · {summary}"
            else:
                tone, glyph = "warn", "!"
            st.html(f'<div class="match-check is-{tone}"><span aria-hidden="true">{glyph}</span>'
                    f'<span>{escape(summary)}</span></div>')

        scores = report.get("scores", {}) or {}
        st.markdown("#### 维度评分")
        score_items = [("技能匹配", "skill"), ("经历匹配", "experience"),
                       ("职责匹配", "responsibility"), ("教育背景", "education"), ("加分项", "bonus")]
        for column, (label, key) in zip(st.columns(5), score_items, strict=True):
            column.metric(label, f"{float(scores.get(key, 0)):.0f} 分")

        left_column, right_column = st.columns(2)
        with left_column:
            show_string_list("你的优势", (report.get("strengths") or report.get("matched_skills") or [])[:3])
        with right_column:
            st.markdown("#### 需要补齐")
            show_tags((report.get("missing_skills") or [])[:6])
            if not report.get("missing_skills"):
                st.caption("暂无明确技能缺口")

        risks = [value for value in (report.get("risks") or [])
                 if not str(value).startswith(("需人工复核：", "自动校验提示（人工已确认）："))]
        if risks:
            show_string_list("需要核对", risks[:2])
        show_string_list("下一步建议", (report.get("suggestions") or [])[:3])

    if actions:
        actions()

    # Corrections describe how the report was produced; they belong after it.
    issues = [item for item in (verification.get("issues") or []) if isinstance(item, dict)]
    corrections = verification.get("corrections") or []
    if issues or corrections:
        with st.container(key="match_report_issues"):
            st.markdown("#### 修正记录")
            if verification.get("correction_applied"):
                st.caption("已按下列修正事项更新报告。" if verification.get("nonblocking")
                           or status in ("passed", "manual_accepted")
                           else "已生成修正版，最新版本尚未通过校验；下列问题来自修正前的报告。")
            for issue in issues[:3]:
                st.markdown(f"**{issue.get('field', '报告内容')}：{issue.get('problem', '')}**")
                st.write("报告原句：", issue.get("claim", ""))
                source = "简历" if issue.get("source") == "resume" else "岗位要求"
                st.write(f"{source}依据：", issue.get("evidence") or "原文未找到支持该断言的依据")
                st.write("修正建议：", issue.get("suggested_fix", ""))
            if corrections:
                show_string_list("本次修正记录", corrections[:6])

    # Raw payloads: the only thing worth collapsing.
    with st.expander("原始解析数据（技术细节）"):
        resume_tab, job_tab = st.tabs(["简历解析", "岗位解析"])
        with resume_tab:
            st.json(report.get("resume_analysis", {}))
        with job_tab:
            st.json(report.get("job_analysis", {}))


def match_progress_updates(status_box, *, resuming: bool = False):
    """Advance only when a real stage finishes; spinner continues between events."""

    stages = (
        {"match_agent", "verify_agent"}
        if resuming
        else {"resume_agent", "jd_agent", "match_agent", "verify_agent"}
    )
    completed: set[str] = set()
    stage = "正在恢复评估…" if resuming else "正在分析简历和岗位要求…"
    bar = st.progress(0.0, text=f"阶段进度 0 / {len(stages)} · {stage}")
    waiting = st.empty()

    def update(event_type, data):
        nonlocal stage
        if event_type == "progress":
            stage = data.get("message", stage)
            status_box.update(label=stage, state="running")
        elif event_type == "heartbeat":
            waiting.caption(
                f"已等待 {data.get('elapsed_seconds', 0)} 秒 · {stage}"
            )
        elif event_type == "node_update":
            node = data.get("node")
            if node in stages and data.get("status") in (
                "completed",
                "passed",
                "warning",
            ):
                completed.add(node)
            if node == "verify_agent" and data.get("status") == "retry":
                completed.discard("match_agent")
                stage = "正在根据校验意见修正报告…"
                status_box.update(label=stage, state="running")
        elif event_type in ("complete", "interrupt"):
            completed.update(stages)
            waiting.empty()
            stage = "等待你审核报告" if event_type == "interrupt" else "报告已完成"
        bar.progress(
            len(completed) / len(stages),
            text=f"阶段进度 {len(completed)} / {len(stages)} · {stage}",
        )

    return update


def show_interview_plan(plan: dict[str, Any]) -> None:
    st.subheader(role_title(plan.get("job_title")))
    with st.container(border=True):
        st.markdown("#### 重点方向")
        show_tags(plan.get("focus_areas") or [])

    questions = plan.get("questions", [])
    if not questions:
        st.info("暂未生成面试问题")
        return

    for index, question in enumerate(questions, start=1):
        question_text = question.get("question", f"面试问题 {index}")
        with st.container(border=True, key=f"interview_question_{index}"):
            st.caption(f"问题 {index:02d} · {question.get('question_type', '面试练习')}")
            st.subheader(question_text)
            st.caption(question.get('purpose', ''))
            show_string_list("回答要点", question.get("answer_points"))


def _common_substring(a: str, b: str) -> int:
    """Length of the longest substring shared by a and b (both are short)."""
    previous = [0] * (len(b) + 1)
    best = 0
    for char_a in a:
        current = [0] * (len(b) + 1)
        for column, char_b in enumerate(b, start=1):
            if char_a == char_b:
                current[column] = previous[column - 1] + 1
                if current[column] > best:
                    best = current[column]
        previous = current
    return best


def _week_plan_ref(week: str, items: list[dict[str, Any]]) -> str:
    """Best-effort link from a weekly sentence back to the plan item it names.

    weekly_plan is prose and items are structured tasks, so the data carries no
    explicit join. Wording usually still overlaps (the week summarises the
    skill), so take the item sharing the longest run of characters — four
    characters is specific enough for these Chinese skill names.
    """
    best_index, best_score = 0, 0
    for index, item in enumerate(items, start=1):
        skill = (item.get("skill") or "").strip()
        if not skill:
            continue
        if skill in week:
            return f"计划 {index:02d}"
        score = _common_substring(skill, week)
        if score > best_score:
            best_index, best_score = index, score
    return f"计划 {best_index:02d}" if best_score >= 4 else ""


def _weekly_timeline(weeks: list[str], items: list[dict[str, Any]]) -> None:
    """One compact row per week; four rows beat a pager holding one line each."""
    rows = []
    for index, week in enumerate(weeks, start=1):
        ref = _week_plan_ref(week, items)
        badge = f'<span class="weekly-ref">{escape(ref)}</span>' if ref else ""
        rows.append(
            f'<div class="weekly-row"><span class="weekly-index">第 {index} 周</span>'
            f'<span class="weekly-body">{escape(week)}</span>{badge}</div>')
    st.html(f'<div class="weekly-timeline">{"".join(rows)}</div>')


def _plan_card_body(item: dict[str, Any], index: int) -> None:
    priority = item.get("priority", "medium")
    priority_name = {"high": "高", "medium": "中", "low": "低"}.get(priority, priority)
    skill = item.get("skill", f"学习任务 {index}")
    st.caption(f"计划 {index:02d} · {priority_name}优先级 · 约 {item.get('estimated_days', 0)} 天")
    st.subheader(skill)
    st.caption(item.get('reason', ''))
    show_string_list("具体行动", item.get("tasks"))


@st.fragment
def _plan_pager(items: list[dict[str, Any]]) -> None:
    """One plan card per page; the pager lives inside the card, as in the
    interview review, so the buttons share the card surface instead of
    floating as separate blocks on the page background."""
    key = "learning_item_page"
    total = len(items)
    current = min(max(int(st.session_state.get(key, 0)), 0), total - 1)
    st.session_state[key] = current
    with st.container(border=True, key=f"learning_item_{current + 1}"):
        _plan_card_body(items[current], current + 1)
        with st.container(key="learning_item_pager"):
            left, dots, right = st.columns([2, 3, 2], vertical_alignment="center")
            if left.button("上一项", icon=":material/chevron_left:", type="secondary",
                           use_container_width=True, disabled=current == 0, key="learning_item_prev"):
                st.session_state[key] = current - 1
                st.rerun(scope="fragment")
            dots.html(dots_html(total, current, noun="项"))
            if right.button("下一项", icon=":material/chevron_right:", type="secondary",
                            use_container_width=True, disabled=current >= total - 1, key="learning_item_next"):
                st.session_state[key] = current + 1
                st.rerun(scope="fragment")


@st.fragment
def _weekly_pager(weeks: list[str]) -> None:
    """One week per page, same control as the interview review."""
    key = "learning_weekly_page"
    total = len(weeks)
    current = min(max(int(st.session_state.get(key, 0)), 0), total - 1)
    st.session_state[key] = current
    with st.container(key="learning_weekly_pager"):
        left, dots, right = st.columns([2, 3, 2], vertical_alignment="center")
        if left.button("上一周", icon=":material/chevron_left:", type="secondary",
                       use_container_width=True, disabled=current == 0, key="learning_week_prev"):
            st.session_state[key] = current - 1
            st.rerun(scope="fragment")
        dots.html(dots_html(total, current, noun="周"))
        if right.button("下一周", icon=":material/chevron_right:", type="secondary",
                        use_container_width=True, disabled=current >= total - 1, key="learning_week_next"):
            st.session_state[key] = current + 1
            st.rerun(scope="fragment")
    st.markdown(weeks[current])


def show_learning_plan(plan: dict[str, Any]) -> None:
    st.subheader(role_title(plan.get("target_role")))
    summary = plan.get("summary", "")
    if summary:
        with st.container(border=True):
            st.write(summary)

    # Weekly schedule first: it answers "what do I do next".
    weeks = [str(week) for week in (plan.get("weekly_plan") or []) if str(week).strip()]
    plan_items = plan.get("items", []) or []
    if weeks:
        with st.container(border=True, key="learning_weekly"):
            st.markdown("#### 每周安排")
            if len(weeks) <= 4:
                _weekly_timeline(weeks, plan_items)
            else:
                _weekly_pager(weeks)

    # One card at a time, paged the same way as the interview review.
    if plan_items:
        _plan_pager(plan_items)


def get_search_score_display(
    result: dict[str, Any], search_mode: str
) -> tuple[str, str, float]:
    """把不同检索模式下的分数映射到统一的展示元组。"""

    source = result.get("source", search_mode)
    if source == "ima":
        return ("检索顺序权重", "ima 知识库", float(result.get("score", 0.0)))
    if source == "local_keyword":
        return ("关键词覆盖率", "本地文件全文检索", float(result.get("score", 0.0)))
    if source == "hybrid_reranked":
        return (
            "相关性",
            "Milvus + BM25 + RRF + " + ("Qwen" if result.get('reranker') == 'qwen' else "BGE"),
            float(result.get("rerank_score", result.get("score", 0.0))),
        )
    if source == "hybrid":
        return (
            "RRF 综合分",
            "Milvus + BM25 + RRF",
            float(result.get("rrf_score", result.get("score", 0.0))),
        )
    if source == "bm25":
        return ("BM25 分数", "BM25", float(result.get("score", 0.0)))

    return ("余弦相似度", "Milvus", float(result.get("score", 0.0)))


@st.dialog("来源原文", width="large")
def show_search_source(result: dict[str, Any]) -> None:
    from career_ui.endpoints import APIError, get_document_preview, get_knowledge_source

    metadata = result.get("chunk_metadata") or {}
    st.caption("本次命中片段")
    st.text(result.get("content", ""))
    try:
        with st.spinner("正在读取来源原文…"):
            if result.get("source") == "ima":
                query = metadata.get("search_query")
                if not query:
                    st.info("请重新执行检索后查看来源")
                    return
                preview = get_knowledge_source(str(result["document_id"]), query)
                st.subheader(preview["title"])
                st.caption("来源：ima 知识库 · 与检索词相关的原文节选")
            else:
                preview = get_document_preview(str(result["document_id"]))
                st.subheader(preview.get("filename") or metadata.get("title") or "来源文件")
                st.caption(('来源：公共资料' if metadata.get('visibility') == 'public' else '来源：我的文件')
                           + ' · 已保存的解析正文')
                if preview.get("truncated"):
                    st.info("原文较长，当前仅展示前部分内容；本次命中片段见上方")
    except APIError as exc:
        st.error(str(exc))
        return
    # 来源文本始终按纯文本展示，防止原文中的 HTML 或链接变成活动内容。
    st.text(preview.get("content") or "暂无可读取正文")


def show_search_results(
    results: list[dict[str, Any]], search_mode: str
) -> None:
    if not results:
        st.info("没有检索到相关内容")
        return

    if any(result.get("source") == "hybrid_reranked" for result in results):
        st.caption("相关性为模型评分，数值越高越相关；不代表相关概率或答案正确率。")

    for index, result in enumerate(results, start=1):
        score_name, source_name, main_score = get_search_score_display(
            result, search_mode
        )
        metadata = result.get("chunk_metadata") or {}
        if result.get('source') != 'ima':
            source_name = ('公共资料' if metadata.get('visibility') == 'public' else '我的文件') + ' · ' + source_name
        title = metadata.get("title") or metadata.get("filename") or "来源资料"
        if result.get("source") == "hybrid_reranked":
            score_text = "<0.0001" if 0 < main_score < 0.0001 else f"{main_score:.4f}"
        else:
            score_text = f"{main_score:.8f}"
        label = (f"结果 {index}｜{title}" if result.get("source") == "ima"
                 else f"结果 {index}｜{score_name} {score_text}")
        with st.expander(label, expanded=index == 1):
            st.caption(f"资料来源：{source_name} · {title}")
            if st.button("查看来源原文", key=f"search_source_{index}_{result.get('document_id')}", type="tertiary"):
                show_search_source(result)
            if result.get("source") == "ima":
                evidence = (result.get("chunk_metadata") or {}).get("evidence")
                st.caption("搜索摘要" if evidence == "search_excerpt" else "原文节选")
            st.text(result.get("content", ""))

            rrf_score = result.get("rrf_score")
            rerank_score = result.get("rerank_score")
            if rrf_score is not None:
                st.caption(f"RRF 分数：{float(rrf_score):.8f}")
            if rerank_score is not None:
                model_name = 'Qwen' if result.get('reranker') == 'qwen' else 'BGE'
                st.caption(f"评分方式：{model_name} 语义相关性重排")

            document_type = result.get("document_type", "")
            st.caption(
                f"文档类型：{DOCUMENT_TYPE_NAMES.get(document_type, document_type)}"
            )
