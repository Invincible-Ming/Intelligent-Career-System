"""Saved preparation plans share the same readable cards as the mini program."""
from datetime import datetime

import streamlit as st

from career_ui.api import APIError
from career_ui.credits import LOCAL_TZ
from career_ui.endpoints import get_runs
from career_ui.presentation import role_title
from career_ui.render import empty_state


@st.fragment
def render_plan_history(kind):
    try:
        rows = get_runs(task_type="interview" if kind == "interview" else "learning_plan", status="completed", limit=20)
    except APIError as exc:
        st.caption(f"历史方案暂时无法加载：{exc}")
        return
    render_plan_cards(kind, rows, rerun_scope="app")


def render_plan_cards(kind, rows, *, rerun_scope="fragment"):
    """Keep cards in the preparation fragment, so selecting one updates its report too."""
    st.subheader("之前的准备方案")
    if not rows:
        empty_state("为下一步留一份计划", "生成的方案会保存在这里。")
    for row in rows:
        plan = row.get("result") or {}
        if not plan:
            continue
        with st.container(border=True):
            label, action = st.columns([5, 1], vertical_alignment="center")
            # /api/runs now resolves 公司 · 岗位 into display_title; fall back to
            # the plan's own role name for runs saved before that existed.
            label.write(row.get("display_title")
                        or role_title(plan.get("job_title") or plan.get("target_role")))
            if row.get("created_at"):
                label.caption(datetime.fromisoformat(row["created_at"]).astimezone(LOCAL_TZ).strftime("%Y/%m/%d %H:%M"))
            if action.button("查看方案", key=f"open_{kind}_{row['run_id']}", type="tertiary"):
                st.session_state[f"{kind}_plan"] = plan
                st.session_state[f"{kind}_plan_run_id"] = str(row["run_id"])
                st.session_state[f"{kind}_plan_source_run_id"] = str((row.get("input_data") or {}).get("match_run_id") or "")
                st.rerun(scope=rerun_scope)
