"""Small, independently rerunning matching controls; IDs remain the identity."""
from html import escape

import streamlit as st
from career_ui.api import APIError, security_options
from career_ui.endpoints import (MATCH_STATUS_NAMES, get_document_preview, match_report_of,
                                 match_run_label, revise_job_description)
from career_ui.render import (document_label, open_job_editor, show_document_preview,
                              show_job_editor, match_stepper)


def _remember_jd_text():
    if "match_jd_text" in st.session_state:
        st.session_state["match_jd_draft"] = st.session_state["match_jd_text"]


@st.fragment
def render_match_setup(*, resume_documents, job_documents, ready_documents, on_run, on_switch, step_area):
    pending_editor = st.session_state.pop("job_editor_target", "")
    if pending_editor:
        show_job_editor({"id": pending_editor})
    # Reserve the outside placeholder during the initial fragment render too.
    stage = 3 if st.session_state.get("match_report") or st.session_state.get("match_paused") else 1
    step_area.html(match_stepper(stage))
    with st.container(key="match_setup"):
        # 数据来自本轮开头的一次拉取。若用户刚在「知识库」页上传了新文档，
        # 这里可能仍是旧快照，给一个显式刷新入口比让用户困惑地看到空列表好。
        # Select by immutable ID; a filename is only display text, never an identity.
        with st.container(key="match_document_heading"):
            title_column, refresh_column = st.columns([5, 1], vertical_alignment="center")
            title_column.html('<div class="form-step"><span>01</span><h3>选择你的简历</h3></div>')
            if refresh_column.button("刷新", icon=":material/refresh:", type="tertiary",
                                     key="refresh_match_documents", use_container_width=True,
                                     help="刷新简历和岗位文件列表；已填写的岗位要求会保留。"):
                st.rerun()
        resume_by_id = {document["id"]: document for document in resume_documents}
        resume_key = "match_resume_document_id"
        if st.session_state.get(resume_key) not in resume_by_id:
            st.session_state.pop(resume_key, None)
        # Picker and its action share one row: the button reads as "view the
        # resume that is currently selected" instead of floating below it.
        picker, view_action = st.columns([3, 1], vertical_alignment="center")
        with picker:
            resume_id = st.selectbox(
                "选择候选人简历", options=list(resume_by_id),
                format_func=lambda identifier: document_label(resume_by_id[identifier]), key=resume_key,
                label_visibility="collapsed",
            )
        selected_resume = resume_by_id.get(resume_id)
        with view_action:
            if selected_resume and st.button(
                "查看简历", key="preview-match-resume", icon=":material/visibility:",
                type="secondary", use_container_width=True,
            ):
                show_document_preview(selected_resume)

        st.html('<div class="form-step"><span>02</span><h3>补充岗位要求</h3></div>')
        jd_source = st.segmented_control(
            "岗位描述 (JD) 来源",
            options=["直接输入", "已上传文档"],
            default=None if "jd_source_choice" in st.session_state else "直接输入",
            selection_mode="single", required=True,
            format_func=lambda value: "粘贴文本" if value == "直接输入" else "选择文件",
            width="stretch",
            key="jd_source_choice",
            on_change=_remember_jd_text,
        )

        # 没有 JD 文档时，在 form 外给出提示与逃生出口。
        # 放在 form 内的按钮无法用 st.button（Streamlit 会直接报错），
        # 而 form_submit_button 会触发整表重跑、状态互相覆盖。
        if jd_source == "已上传文档" and not job_documents:
            st.warning(
                "你还没有上传过「岗位描述」类型的文档，"
                "所以这里无法选择已上传的 JD。"
            )
            st.caption(
                f"当前可用的已就绪文档共 {len(ready_documents)} 份，"
                f"其中简历 {len(resume_documents)} 份。"
                "请到「知识库」页上传岗位描述，或切换回「直接输入」。"
            )
            # on_click 回调在本次脚本运行之前执行，
            # 因此可以直接改session_state[jd_source_choice] 而不触发
            # StreamlitWidgetAlreadyInstantiatedError。
            st.button(
                "改用直接输入 JD",
                key="switch_to_jd_text",
                use_container_width=True,
                on_click=on_switch,
            )

        selected_job = None
        if jd_source == "已上传文档":
            job_by_id = {document["id"]: document for document in job_documents}
            job_key = "match_job_document_id"
            if st.session_state.get(job_key) not in job_by_id:
                st.session_state.pop(job_key, None)
            job_id = st.selectbox(
                "选择岗位描述文档",
                options=list(job_by_id),
                format_func=lambda identifier: document_label(job_by_id[identifier]),
                key=job_key,
            )
            selected_job = job_by_id.get(job_id)
            if selected_job:
                preview_column, edit_column = st.columns(2, gap="small")
                if preview_column.button("查看所选岗位原文", key="preview-match-job",
                                         use_container_width=True):
                    show_document_preview(selected_job)
                if edit_column.button("编辑岗位信息", key="edit-match-job", use_container_width=True):
                    open_job_editor(selected_job["id"])

        # Keep text submission in the form; selectors stay outside for immediate previews.
        jd_text = ""
        if "match_jd_text" not in st.session_state:
            st.session_state["match_jd_text"] = st.session_state.get("match_jd_draft", "")
        if jd_source == "直接输入":
            jd_text = st.text_area(
                "输入岗位描述 (JD)",
                placeholder="粘贴工作职责和任职要求即可，岗位名称可不填…",
                height=200,
                max_chars=security_options()["jd_max_input_chars"],
                key="match_jd_text",
                on_change=_remember_jd_text,
            )

        st.caption("不含岗位名称也可以匹配，分析以你提供的要求为准。")
        research_approved = st.toggle("补充公开岗位资料", value=False,
                                      help="开启后允许联网查询相关信息；只粘贴岗位要求也可正常匹配。")
        can_match = bool(
            selected_resume
            and (
                    (jd_source == "直接输入" and jd_text.strip())
                    or (jd_source == "已上传文档" and selected_job)
            )
        )

        # 不置灰：Streamlit 的 form 提交值只在下一轮脚本运行才可用，
        # 禁用态会依据上一轮的输入判定，导致刚填完 JD 仍点不动。
        match_submitted = st.button(
            "开始岗位匹配",
            type="primary",
            use_container_width=True,
        )

        if match_submitted:
            if not can_match:
                st.warning("请先选择简历，并补全岗位描述（直接输入正文或选择已上传文档）。")
            else:
                on_run(
                    selected_resume=selected_resume,
                    selected_job=selected_job,
                    jd_source=jd_source,
                    jd_text=jd_text,
                    research_approved=research_approved,
                )



@st.fragment
def render_match_history(history_runs, all_documents, *, on_delete):
    """History controls rerun locally; opening a delete dialog must not reload the whole page."""
    st.subheader("匹配历史")
    if history_runs:
        paused_count = sum(1 for r in history_runs if r.get("status") == "paused")
        with st.container(key="match_history"):
            if paused_count:
                st.info(f"检测到 **{paused_count}** 个已挂起、等待人工审核的任务，可直接载入继续。")
            for run in history_runs:
                run_id = str(run["run_id"])
                status = run.get("status")
                with st.container(border=True, key=f"match_history_{run_id}"):
                    col_info, col_state, col_action, col_delete = st.columns(
                        [5.3, 1, 1.3, .9], vertical_alignment="center",
                    )
                    with col_info:
                        st.markdown(f"**{match_run_label(run, all_documents)}**")
                    with col_state:
                        status_class = status if status in ("completed", "paused", "failed", "running") else "unknown"
                        status_label = MATCH_STATUS_NAMES.get(status, str(status))
                        st.html(f'<span class="match-run-status {status_class}" role="status">'
                                f'{escape(status_label)}</span>')
                    with col_action:
                        if status == "paused":
                            if st.button("载入审核", key=f"load-run-{run_id}", use_container_width=True):
                                res_data = run.get("result") or {}
                                st.session_state["match_run_id"] = run_id
                                st.session_state["match_thread_id"] = run_id
                                st.session_state["match_paused"] = True
                                st.session_state["preliminary_report"] = res_data.get("current_report") or res_data
                                st.session_state.pop("match_report", None)
                                st.success("已成功加载任务存档！")
                                st.rerun()
                        elif status == "completed":
                            if st.button("查看报告", key=f"view-run-{run_id}", use_container_width=True):
                                report = match_report_of(run)
                                if not report:
                                    st.warning("该任务没有可展示的报告")
                                else:
                                    st.session_state["match_report"] = report
                                    st.session_state["reveal_match_report"] = True
                                    st.session_state["match_paused"] = False
                                    st.session_state.pop("preliminary_report", None)
                                    st.session_state["match_run_id"] = run_id
                                    st.session_state["match_thread_id"] = run_id
                                    st.rerun()
                        else:
                            st.caption("—")
                    with col_delete:
                        can_delete = status in ("completed", "failed", "paused")
                        if st.button(
                            "删除", key=f"delete-match-run-{run_id}", use_container_width=True,
                            disabled=not can_delete,
                            help=None if can_delete else "任务正在运行，请等待完成后再删除",
                        ):
                            on_delete(run_id, match_run_label(run, all_documents))
                    if status == "failed" and run.get("error_message"):
                        st.caption(f"失败原因：{run['error_message']}")
    else:
        st.caption("暂无历史匹配任务，完成第一次匹配后会显示在这里。")
