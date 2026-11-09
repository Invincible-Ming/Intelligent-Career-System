"""Preparation controls and generated/saved plans rerun as a single local panel."""
import streamlit as st

from career_ui.api import APIError
from career_ui.config import DIFFICULTY_NAMES
from career_ui.endpoints import (
    create_interview_plan,
    create_learning_plan,
    fetch_match_context,
    get_runs,
    match_run_label,
)
from career_ui.fragments import fragment_data, invalidate_fragment_data
from career_ui.plans import render_plan_cards
from career_ui.render import empty_state, show_interview_plan, show_learning_plan


def _refresh_preparation(kind):
    invalidate_fragment_data("preparation_context")
    invalidate_fragment_data(kind + "_history")


def _remember_plan(kind, response, source):
    try:
        rows = fragment_data(kind + "_history", lambda: get_runs(
            task_type="interview" if kind == "interview" else "learning_plan", status="completed", limit=20))
    except APIError:
        return  # A failed history read must not turn a successful paid generation into an error.
    identifier = str(response.get("run_id") or "")
    if identifier:
        rows[:] = [row for row in rows if str(row["run_id"]) != identifier]
        rows.insert(0, {**response, "input_data": {**(response.get("input_data") or {}), "match_run_id": source}})


def _history(kind):
    try:
        rows = fragment_data(kind + "_history", lambda: get_runs(
            task_type="interview" if kind == "interview" else "learning_plan", status="completed", limit=20))
    except APIError as exc:
        st.caption(f"历史方案暂时无法加载：{exc}")
        return
    render_plan_cards(kind, rows)


@st.fragment
def render_interview_panel(*, open_match):
    with st.container(key="interview_setup"):
        heading, refresh = st.columns([5, 1], vertical_alignment="center")
        heading.subheader("准备面试题")
        refresh.button("刷新", key="interview_refresh_matches", type="tertiary", icon=":material/refresh:",
                       on_click=_refresh_preparation, args=("interview",))
        history_runs, all_documents = fragment_data("preparation_context", fetch_match_context)
        completed_runs = [r for r in history_runs if r.get("status") == "completed"]

        if completed_runs:
            by_id = {str(run["run_id"]): run for run in completed_runs}
            source_key = "interview_source_match"
            if st.session_state.get(source_key) not in by_id:
                current = str(st.session_state.get("match_run_id") or "")
                st.session_state[source_key] = current if current in by_id else next(iter(by_id))
            interview_run_id = st.selectbox(
                "选择岗位匹配任务", options=list(by_id), key=source_key,
                format_func=lambda identifier: match_run_label(by_id[identifier], all_documents),
                help="面试题将基于该任务中匹配出的岗位要求与能力缺口生成",
            )
        else:
            empty_state("从一次岗位匹配开始", "完成匹配后，在这里获得围绕岗位要求与能力差距的面试问题。")
            if st.button("前往岗位匹配", key="interview_open_match"):
                open_match()
            interview_run_id = None

        interview_left, interview_right = st.columns(2)
        with interview_left:
            interview_difficulty = st.selectbox(
                "面试难度",
                options=["junior", "intermediate", "senior"],
                format_func=lambda value: DIFFICULTY_NAMES[value],
                key="interview_difficulty",
            )
        with interview_right:
            interview_question_count = st.slider(
                "预测题目数量", min_value=3, max_value=15,
                value=None if "interview_count" in st.session_state else 8, key="interview_count",
            )

        if st.button(
                "生成面试题",
                type="primary",
                disabled=not interview_run_id,
                use_container_width=False,
        ):
            try:
                with st.spinner("正在根据岗位要求和你的经历准备面试题…"):
                    interview_response = create_interview_plan(
                        match_run_id=interview_run_id,
                        difficulty=interview_difficulty,
                        question_count=interview_question_count,
                    )

                interview_result = interview_response.get("result")
                if not interview_result:
                    raise APIError("面试接口未返回有效结果")

                st.session_state["interview_plan"] = interview_result
                st.session_state["interview_plan_source_run_id"] = interview_run_id
                st.session_state["interview_plan_run_id"] = str(interview_response.get("run_id") or "")
                _remember_plan("interview", interview_response, interview_run_id)
                st.success("面试题目生成完成！")
            except APIError as exc:
                st.error(str(exc))

    interview_plan = st.session_state.get("interview_plan")
    if interview_plan:
        st.divider()
        show_interview_plan(interview_plan)
    _history("interview")


@st.fragment
def render_learning_panel(*, open_match):
    with st.container(key="learning_setup"):
        heading, refresh = st.columns([5, 1], vertical_alignment="center")
        heading.subheader("制定学习计划")
        refresh.button("刷新", key="learning_refresh_matches", type="tertiary", icon=":material/refresh:",
                       on_click=_refresh_preparation, args=("learning",))
        history_runs, all_documents = fragment_data("preparation_context", fetch_match_context)
        completed_runs = [r for r in history_runs if r.get("status") == "completed"]

        if completed_runs:
            by_id = {str(run["run_id"]): run for run in completed_runs}
            source_key = "learning_source_match"
            if st.session_state.get(source_key) not in by_id:
                current = str(st.session_state.get("match_run_id") or "")
                st.session_state[source_key] = current if current in by_id else next(iter(by_id))
            learning_run_id = st.selectbox(
                "选择岗位匹配任务", options=list(by_id), key=source_key,
                format_func=lambda identifier: match_run_label(by_id[identifier], all_documents),
                help="系统将基于该匹配任务中找出的缺失技能制定学习路径",
            )
        else:
            empty_state("先确定你的目标岗位", "完成一次岗位匹配后，结合可投入的时间，制定适合自己的学习安排。")
            if st.button("前往岗位匹配", key="learning_open_match"):
                open_match()
            learning_run_id = None

        learning_left, learning_right = st.columns(2)
        with learning_left:
            available_weeks = st.slider("学习周期（周）", min_value=1, max_value=24,
                                       value=None if "learning_weeks" in st.session_state else 4, key="learning_weeks")
        with learning_right:
            hours_per_week = st.slider("每周投入时间（小时）", min_value=1, max_value=40,
                                      value=None if "learning_hours" in st.session_state else 10, key="learning_hours")

        if st.button(
                "生成学习计划",
                type="primary",
                disabled=not learning_run_id,
                use_container_width=False,
        ):
            try:
                with st.spinner("正在安排学习重点与每周计划…"):
                    learning_response = create_learning_plan(
                        match_run_id=learning_run_id,
                        available_weeks=available_weeks,
                        hours_per_week=hours_per_week,
                    )

                learning_result = learning_response.get("result")
                if not learning_result:
                    raise APIError("学习计划接口未返回有效结果")

                st.session_state["learning_plan"] = learning_result
                st.session_state["learning_plan_source_run_id"] = learning_run_id
                st.session_state["learning_plan_run_id"] = str(learning_response.get("run_id") or "")
                _remember_plan("learning", learning_response, learning_run_id)
                st.success("学习路线规划完成！")
            except APIError as exc:
                st.error(str(exc))

    learning_plan = st.session_state.get("learning_plan")
    if learning_plan:
        st.divider()
        show_learning_plan(learning_plan)
    _history("learning")


