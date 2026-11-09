"""
智能求职 Multi-Agent 系统 Streamlit 前端 (支持 Human-in-the-loop 人机协同、会话断点读档与简洁对话布局)。

UI 架构特点：
- 对话布局：顶部功能导航、侧边历史列表和原生底部输入框
- SSE 逐字打字机：基于 Streamlit 原生 st.write_stream 实现
- 任务存档与断点恢复：支持刷新/重启后一键读档恢复 paused 任务
- 人机协同干预：捕获 LangGraph interrupt 中断事件并提供交互卡片唤醒
- Multi-Agent 状态流：Fan-out 并发与 Self-Correction 纠错流式反馈
- 混合检索与知识库：Dense + BM25 + RRF + BGE Reranker
"""

from __future__ import annotations

import os

from html import escape
from urllib.parse import quote
from typing import Any
from urllib.parse import urlsplit

import streamlit as st
from career_ui.brand import APP_ICON, DESCRIPTOR, INTRO, NAME, TAGLINE, brand_html
from career_ui.credits import render_credit_account, render_credit_admin_page, render_credits_page
from career_ui.theme import apply_theme, preserve_drafts
from career_ui.matching import render_match_history, render_match_setup
from career_ui.preparation import render_interview_panel, render_learning_panel
from career_ui.mock_interview import render_mock_interview_panel
from career_ui.evaluation import render_evaluation_page
from career_ui.chat import begin_chat, render_chat_history, render_chat_composer
from career_ui.sidebar import render_chat_sidebar
from career_ui.links import apply_page_link, pricing_page_url

# ----------------------------------------------------------------------
# 基础配置
# ----------------------------------------------------------------------

API_BASE_URL = os.getenv(
    "API_BASE_URL",
    "http://localhost:8000",
).rstrip("/")

SHORT_TIMEOUT = 20
LONG_TIMEOUT = 600

# ----------------------------------------------------------------------
# 页面配置与界面样式
# ----------------------------------------------------------------------

st.set_page_config(
    page_title=f"{NAME} · AI 求职搭子",
    page_icon=str(APP_ICON),
    layout="wide",
    initial_sidebar_state="auto",
)

# Keep presentation separate from authentication and business logic.
apply_theme()


# ----------------------------------------------------------------------
# API 客户端封装
# ----------------------------------------------------------------------



# ----------------------------------------------------------------------
# 可复用模块：API 客户端 / 会话 / 业务接口 / 视图组件
# ----------------------------------------------------------------------

from career_ui.api import (  # noqa: E402
    APIError,
    request_api,
    security_options,
    stream_match_api,
    stream_match_resume_api,
)
from career_ui.endpoints import (  # noqa: E402
    delete_match_run,
    fetch_match_context,
    get_conversation_messages,
    match_report_of,
)
from career_ui.knowledge import render_knowledge_page  # noqa: E402
from career_ui.retrieval import render_match_strategy  # noqa: E402
from career_ui.render import (  # noqa: E402
    account_identity,
    account_usage,
    empty_state,
    match_progress_updates,
    match_stepper,
    show_match_report,
)
from career_ui.session import (  # noqa: E402
    auth_cookie_name,
    browser_auth_component,
    browser_auth_urls,
    clear_browser_cookie,
    fetch_security_options,
    reset_login_state,
)


def _switch_to_direct_jd_input() -> None:
    """把 JD 来源切回「直接输入」。

    必须通过按钮的 on_click 回调修改 session_state：
    在同一次脚本运行里直接赋值会抛
    StreamlitWidgetAlreadyInstantiatedError（widget 已实例化后再改其 key）。
    """

    st.session_state["jd_source_choice"] = "直接输入"


def _continue_nonblocking_review() -> None:
    """Finish legacy technical-only pauses without a model call or a claimed human approval."""
    if not st.session_state.get("match_paused"):
        return
    report = st.session_state.get("preliminary_report") or {}
    review = report.get("verification") or {}
    if review.get("status") not in ("timeout", "service_error") or review.get("issues") or review.get("unresolved_issues"):
        return
    thread_id = st.session_state.get("match_thread_id")
    if not thread_id or st.session_state.get("unverified_continue_attempted") == thread_id:
        return
    st.session_state["unverified_continue_attempted"] = thread_id
    try:
        with st.spinner("正在展示匹配报告…"):
            outcome = request_api("POST", "/api/match/resume", json={"thread_id": thread_id}, timeout=LONG_TIMEOUT)
        if outcome.get("status") == "completed":
            st.session_state["match_report"] = match_report_of(outcome)
            st.session_state["match_paused"] = False
            st.session_state.pop("preliminary_report", None)
            st.rerun()
    except APIError as exc:
        st.warning(f"暂未能恢复报告：{exc}")


def _clear_deleted_match_state(deleted_run_ids: list[str]) -> None:
    identifiers = set(deleted_run_ids)
    current_deleted = any(
        str(st.session_state.get(key) or "") in identifiers
        for key in ("match_run_id", "match_thread_id")
    )
    if current_deleted:
        for key in ("match_run_id", "match_thread_id", "match_report", "preliminary_report", "match_paused"):
            st.session_state.pop(key, None)
    for name in ("interview_plan", "learning_plan"):
        source = st.session_state.get(f"{name}_source_run_id")
        plan_run = st.session_state.get(f"{name}_run_id")
        if source in identifiers or plan_run in identifiers or (current_deleted and source is None):
            for key in (name, f"{name}_source_run_id", f"{name}_run_id"):
                st.session_state.pop(key, None)


@st.dialog("删除匹配记录", width="small")
def _confirm_delete_match_run(run_id: str, label: str) -> None:
    st.write("确认删除这次匹配报告及由它生成的面试、学习计划？")
    st.caption(label)
    st.caption("删除后无法恢复，已上传的简历和岗位文档将保留。")
    confirm, cancel = st.columns(2)
    if confirm.button("确认删除", type="primary", use_container_width=True):
        try:
            response = delete_match_run(run_id)
        except APIError as exc:
            st.error(str(exc))
            return
        _clear_deleted_match_state(response.get("deleted_run_ids") or [run_id])
        st.session_state["match_delete_notice"] = "匹配记录已删除"
        st.rerun(scope="app")
    if cancel.button("取消", use_container_width=True):
        st.rerun(scope="app")


def _run_match_flow(
        *,
        selected_resume: dict[str, Any],
        selected_job: dict[str, Any] | None,
        jd_source: str,
        jd_text: str,
        research_approved: bool = False,
        step_area=None,
) -> None:
    """执行岗位匹配流式请求并把结果写入 session_state。"""

    payload: dict[str, Any] = {
        "resume_document_id": selected_resume["id"], "research_approved": research_approved,
    }
    if jd_source == "直接输入":
        payload["jd_text"] = jd_text.strip()
    else:
        payload["jd_document_id"] = selected_job["id"]

    previous_result = {key: st.session_state[key] for key in (
        "match_report", "match_run_id", "match_paused", "match_thread_id", "preliminary_report",
    ) if key in st.session_state}
    received_result = False
    if step_area is not None:
        step_area.html(match_stepper(2))
    # A failed new attempt must not discard the last completed report.
    st.session_state.pop("match_report", None)
    st.session_state.pop("match_run_id", None)
    st.session_state.pop("match_paused", None)
    st.session_state.pop("match_thread_id", None)
    st.session_state.pop("preliminary_report", None)

    # 动态流式状态框展示
    with st.status("正在分析简历和岗位要求…", expanded=True) as status_box:

        update_progress = match_progress_updates(status_box)

        try:
            for event_type, data in stream_match_api(payload):
                update_progress(event_type, data)
                if event_type == "init":
                    run_id = data.get("run_id")
                    if run_id:
                        st.session_state["match_run_id"] = run_id
                        st.session_state["match_thread_id"] = run_id
                    st.caption("任务已创建，正在准备分析。")

                elif event_type == "start":
                    st.write("正在同时分析简历与岗位要求。")

                # 兼容公开调研提示；匹配报告不再逐字输出。
                elif event_type == "token":
                    node = data.get("node")
                    if node == "match_agent":
                        st.markdown(data.get("content", ""))

                elif event_type == "node_update":
                    node = data.get("node")
                    msg = data.get("message", "")

                    if node == "resume_agent":
                        st.write(msg)
                    elif node == "jd_agent":
                        st.write(msg)
                    elif node == "match_agent":
                        score = data.get("score")
                        score_info = f" (初评总分: {score}分)" if score else ""
                        st.write(f"{msg}{score_info}")
                    elif node == "verify_agent":
                        if data.get("status") == "passed":
                            status_box.write(msg)
                        elif data.get("nonblocking"):
                            status_box.info(msg)
                        else:
                            status_box.warning(msg)
                            if data.get("feedback"):
                                status_box.caption(data["feedback"])

                # 捕获人机协同挂起事件
                elif event_type == "interrupt":
                    received_result = True
                    st.session_state["reveal_match_report"] = True
                    st.session_state["match_paused"] = True
                    st.session_state["match_thread_id"] = data.get("thread_id")
                    st.session_state["preliminary_report"] = data.get("current_report")
                    status_box.update(
                        label="自动校验未通过，等待人工审核",
                        state="complete",
                        expanded=True,
                    )
                    st.rerun()

                elif event_type == "complete":
                    report = data.get("report")
                    if report:
                        received_result = True
                        st.session_state["reveal_match_report"] = True
                        st.session_state["match_report"] = report
                        status_box.update(
                            label="匹配报告已生成，自动校验未完成" if data.get("verification_nonblocking") else "岗位多维匹配与事实校验全部完成！",
                            state="complete",
                            expanded=False,
                        )
                        st.rerun(scope="app")

                elif event_type == "error":
                    st.error(f"执行异常：{data.get('message')}")
                    status_box.update(
                        label="匹配中断",
                        state="error",
                        expanded=True,
                    )
                    break

        except APIError as exc:
            st.error(str(exc))
            status_box.update(
                label="请求失败",
                state="error",
                expanded=True,
            )
        finally:
            if not received_result:
                for key in ("match_report", "match_run_id", "match_paused", "match_thread_id", "preliminary_report"):
                    st.session_state.pop(key, None)
                st.session_state.update(previous_result)
                if previous_result.get("match_report"):
                    st.caption("上一次报告已保留，可继续查看或重新尝试。")
            if step_area is not None:
                stage = 3 if st.session_state.get("match_report") or st.session_state.get("match_paused") else 1
                step_area.html(match_stepper(stage))


# ----------------------------------------------------------------------
# 顶部页面标签
# ----------------------------------------------------------------------

# Authentication must run before loading or rendering private tabs.
# 注意：不要把返回值绑定到 security_options这个名字——
# 它已被导入为函数，会遮蔽后续 security_options() 调用。
try:
    fetch_security_options()
except APIError as exc:
    st.error(str(exc))
    st.stop()

login_area = st.empty()
navigation_area = st.empty()
private_area = st.empty()
with st.sidebar.container(key="sidebar_shell"):
    chat_sidebar_area = st.empty()
    account_area = st.empty()

if st.session_state.get('clear_browser_session'):
    private_area.empty()
    account_area.empty()
    navigation_area.empty()
    chat_sidebar_area.empty()
    with login_area.container():
        clear_browser_cookie()

if not st.session_state.get('access_token'):
    cookie_token = st.context.cookies.get(auth_cookie_name())
    if cookie_token and 32 <= len(cookie_token) <= 128:
        # /auth/me below verifies validity before any private content is rendered.
        st.session_state.access_token = cookie_token

with login_area.container():
    if not st.session_state.get('access_token'):
        private_area.empty()
        account_area.empty()
        navigation_area.empty()
        chat_sidebar_area.empty()
        st.markdown("""
        <style>
        header[data-testid="stHeader"],
        [data-testid="stSidebar"],
        [data-testid="stExpandSidebarButton"],
        [data-testid="stSidebarCollapsedControl"],
        [data-testid="collapsedControl"] { display: none !important; }
        [data-testid="stAppViewContainer"] {
            background: var(--background-color);
        }
        [data-testid="stMainBlockContainer"] {
            min-height: 100dvh;
            padding: 2rem 1.25rem !important;
            display: flex;
            align-items: center;
            justify-content: center;
        }
        [data-testid="stMainBlockContainer"] > [data-testid="stVerticalBlock"] { width: 100%; }
        .st-key-auth_card {
            width: 100%; max-width: 460px; margin: 0 auto;
            padding: 2.3rem; border: 1px solid var(--ui-line); border-radius: 18px;
            background: var(--ui-surface); color: var(--text-color);
            box-shadow: var(--ui-shadow-panel);
        }
        .auth-brand { text-align: center; font-size: 2.3rem; color: var(--ui-accent); }
        .auth-title { text-align: center; font-size: 1.05rem; font-weight: 600; margin-top: .4rem; }
        .auth-subtitle { text-align: center; color: var(--ui-muted); font-size: .9rem; margin: .7rem 0 1.5rem; }
        .st-key-auth_card [data-testid="stForm"] { border: 0; padding: 0; }
        .st-key-auth_card [data-baseweb="tab-list"] { gap: 0; }
        .st-key-auth_card [data-baseweb="tab"] { flex: 1; justify-content: center; }
        .st-key-auth_card [role="tablist"] { gap: 0; }
        .st-key-auth_card [role="tab"] { flex: 1; justify-content: center; }
        .st-key-auth_card [data-testid="stFormSubmitButton"] button {
            border-radius: 10px; min-height: 44px;
        }
        @media (max-width: 520px) {
            .st-key-auth_card { padding: 1.5rem; border-radius: 18px; }
        }
        </style>
        """, unsafe_allow_html=True)
        with st.container(key='auth_card'):
            st.markdown(
                brand_html("auth-logo")
                + f'<div class="auth-title">{DESCRIPTOR}</div>'
                + f'<div class="auth-subtitle">{TAGLINE}</div>',
                unsafe_allow_html=True,
            )
            login_tab, register_tab = st.tabs(['登录', '注册'])
            with login_tab:
                browser_base, return_to = browser_auth_urls()
                if urlsplit(browser_base).hostname != urlsplit(return_to).hostname:
                    st.error('登录需要前后端使用同一域名，请配置 BROWSER_API_BASE_URL。')
                else:
                    browser_auth_component()(data={"mode": "login", "url": browser_base + '/api/auth/browser-login',
                                                   "return_to": return_to}, key="browser_login")
            with register_tab:
                if security_options()['registration_enabled']:
                    with st.form('register_form'):
                        new_username = st.text_input('新用户名', max_chars=32)
                        new_password = st.text_input('新密码', type='password', max_chars=128)
                        confirmation = st.text_input('确认密码', type='password', max_chars=128)
                        st.caption('用户名 3–32 位字母、数字或下划线；密码 12–128 位。')
                        register_submitted = st.form_submit_button('注册账号', type='primary', use_container_width=True)
                    if register_submitted:
                        if new_password != confirmation:
                            st.error('两次密码不一致')
                        else:
                            try:
                                request_api('POST', '/api/auth/register',
                                            json={'username': new_username, 'password': new_password})
                                st.success('注册成功，请在登录页登录。')
                            except APIError as exc:
                                st.error(str(exc))
                else:
                    st.info('当前未开放注册，请联系管理员获取账号。')
        st.stop()

login_area.empty()

try:
    st.session_state.auth_user = request_api('GET', '/api/auth/me')
    st.session_state.ui_page_revision = st.session_state.get("ui_page_revision", 0) + 1
except APIError as exc:
    st.error(str(exc))
    st.stop()


def select_page(page: str):
    st.session_state.active_page = page
    if st.query_params.get("page") != page:
        st.query_params["page"] = page  # keeps the URL shareable


def _toggle_rematch() -> None:
    st.session_state["match_rematch_open"] = not st.session_state.get("match_rematch_open", False)


def open_match_page():
    select_page("match")
    st.rerun(scope="app")


def nav_links(pages: dict, active: str, *, cls: str, aria: str, glide: bool = False) -> str:
    """Plain anchors: real URLs, and the selected state is fully ours to style.

    With glide=True a single pill element is positioned behind the active link
    and slides between items; the anchors themselves stay unstyled background-wise.
    """
    items = "".join(
        f'<a class="nav-link{" is-active" if key == active else ""}" href="?page={quote(key)}"'
        + (' aria-current="page"' if key == active else "")
        + f">{escape(label)}</a>"
        for key, label in pages.items())
    pill = '<span class="nav-glide" aria-hidden="true"></span>' if glide else ""
    return f'<nav class="{cls}" aria-label="{escape(aria)}">{pill}{items}</nav>'


def career_navigation(page: str):
    with st.container(key="career_navigation"):
        st.html(nav_links({"match": "岗位匹配", "interview": "面试准备", "learning": "学习计划"},
                          page, cls="career-tabs", aria="求职模块"))


def career_header(page: str, title: str):
    """Page title and module tabs on one row; no eyebrow/description layer."""
    navigation = nav_links({"match": "岗位匹配", "interview": "面试准备", "learning": "学习计划"},
                           page, cls="career-tabs", aria="求职模块")
    st.html(f'<header class="career-page-header"><h1>{escape(title)}</h1>{navigation}</header>')


def report_next_actions():
    """Two entry cards instead of two buttons: each states what you get."""
    cards = (
        ("interview", "准备面试", "针对这个岗位模拟真实面试，练习表达与追问",
         ":material/mic:", "interview"),
        ("learning", "制定学习计划", "按能力缺口安排每周学习内容与交付物",
         ":material/menu_book:", "learning"),
    )
    columns = st.columns(2, gap="medium")
    for column, (key, title, description, icon, target) in zip(columns, cards, strict=True):
        with column, st.container(border=True, key=f"match_next_{key}"):
            st.html(f'<div class="match-next-title">{title}</div>'
                    f'<div class="match-next-desc">{description}</div>')
            if st.button("开始", key=f"match_next_btn_{key}", type="secondary",
                         icon=icon, use_container_width=True):
                select_page(target)
                st.rerun()



def report_menu():
    """One action does not deserve a menu — expose the delete button directly."""
    current_run_id = st.session_state.get("match_run_id")
    if current_run_id:
        if st.button("删除", key="delete-current-match", type="secondary",
                     icon=":material/delete:", use_container_width=True):
            _confirm_delete_match_run(str(current_run_id), "当前匹配报告")


def start_new_chat():
    from career_ui.chat import cancel_active_chat
    cancel_active_chat()
    st.session_state.active_page = "chat"
    st.session_state.conversation_id = None
    st.session_state.chat_messages = []
    st.session_state.rename_target = None


def open_conversation(identifier):
    from career_ui.chat import cancel_active_chat
    cancel_active_chat()
    st.session_state.conversation_id = identifier
    st.session_state.chat_messages = get_conversation_messages(identifier)
    st.session_state.active_page = "chat"
    st.rerun(scope="app")


@st.dialog("关于简面职说")
def show_about():
    st.html(brand_html("about-logo"))
    st.markdown(f"**{DESCRIPTOR}**")
    st.write(TAGLINE)
    st.caption(INTRO)
    st.markdown("- 智能对话：梳理思路，解答求职问题\n"
                "- 知识库：整理资料，随时检索\n"
                "- 岗位匹配：看清优势、差距与改进方向\n"
                "- 面试准备与学习计划：让下一步更具体")


def queue_about():
    """让账户浮层重新挂载（收起）后再弹关于对话框，避免两个浮层叠在一起。"""
    st.session_state.about_pending = True
    st.session_state.account_menu_generation += 1


st.session_state.setdefault("active_page", "chat")
st.session_state.setdefault("conversation_id", None)
st.session_state.setdefault("chat_messages", [])
st.session_state.setdefault("rename_target", None)
st.session_state.setdefault("account_menu_generation", 0)
st.session_state.setdefault("about_pending", False)
preserve_drafts()

is_admin = st.session_state.auth_user.get("is_admin", False)
queued_indexing = security_options().get("knowledge_provider") in ("subscription", "credits")
ima_mode = st.session_state.auth_user.get("knowledge_provider", security_options().get("knowledge_provider")) == "ima"

page_options = {
    "chat": "智能对话",
    "knowledge": "知识库",
    "match": "岗位匹配",
    "interview": "面试准备",
    "learning": "学习计划",
    "credits": "我的积分",
}
if is_admin and not ima_mode:
    page_options["evaluation"] = "评测"
if is_admin:
    page_options["credit_admin"] = "积分管理"
# Read the address first: apply_page_link() may strip it, but we write it back
# below so every page stays addressable (?page=interview) and back/forward works.
_url_page = st.query_params.get("page")
apply_page_link(page_options)
active_page = _url_page if _url_page in page_options else st.session_state.active_page
if active_page not in page_options:
    active_page = "chat"
st.session_state.active_page = active_page
if st.query_params.get("page") != active_page:
    st.query_params["page"] = active_page

# 页面级侧边栏：仅智能对话显示（会话列表/账户区都在侧边栏），其余页面整栏隐藏。
if active_page != "chat":
    st.markdown(
        "<style>[data-testid='stSidebar'], [data-testid='stSidebarCollapsedControl'], "
        "[data-testid='stExpandSidebarButton'] {display: none;}</style>",
        unsafe_allow_html=True,
    )

with navigation_area.container():
    with st.container(key="app_header"):
        brand, navigation, account_column = st.columns([1.2, 5, .45], gap="small", vertical_alignment="center")
        brand.html(brand_html())
        with navigation:
            with st.container(key="top_navigation"):
                navigation_pages = {"chat": "对话", "knowledge": "资料", "match": "求职", "credits": "我的"}
                if "evaluation" in page_options:
                    navigation_pages["evaluation"] = "评测"
                navigation_active = "match" if active_page in ("interview", "learning") else (
                    "credits" if active_page == "credit_admin" else active_page)
                st.html(nav_links(navigation_pages, navigation_active, cls="app-nav",
                              aria="主导航"))
        with account_column:
            account_area = st.empty()

if active_page == "chat":
    with chat_sidebar_area.container():
        render_chat_sidebar(on_new=start_new_chat, on_open=open_conversation)

with account_area.container():
    with st.container(key="header_account"):
        username = st.session_state.auth_user['username']
        # The account menu is available from every page in the header.
        # Remount on navigation so an open portal cannot cover the destination page,
        # and on "about" so the popover closes before the dialog opens.
        with st.popover(
                f"{username} 的账户",
                key=f"account_popover_{active_page}_{st.session_state.account_menu_generation}",
                use_container_width=True, on_change="rerun") as account_popover:
            with st.container(key="account_menu"):
                account_identity(st.session_state.auth_user)
                # Hidden menus should not mount periodic balance refreshes.
                if account_popover.open:
                    render_credit_account()
                    with st.container(key="quota_section"):
                        try:
                            usage = request_api('GET', '/api/auth/usage')
                        except APIError:
                            usage = None
                        account_usage(usage)
                with st.container(key="account_actions"):
                    if is_admin and st.button('积分管理', icon=":material/manage_accounts:",
                                              key="open_credit_admin", type="tertiary", use_container_width=True):
                        select_page("credit_admin")
                        st.rerun()
                    if st.button('积分明细', icon=":material/receipt_long:", key="open_credit_page",
                                 type="tertiary", use_container_width=True):
                        select_page("credits")
                        st.rerun()
                    st.link_button("积分规则", pricing_page_url(), key="account_credit_rules",
                                   icon=":material/info:", type="tertiary", use_container_width=True)
                    if st.button('退出登录', icon=":material/logout:", key="account_logout",
                                 type="tertiary", use_container_width=True):
                        try:
                            request_api('POST', '/api/auth/logout')
                        except APIError:
                            pass
                        private_area.empty()
                        account_area.empty()
                        navigation_area.empty()
                        chat_sidebar_area.empty()
                        reset_login_state()
                    st.button("关于简面职说", key="account_about", icon=":material/chat_bubble:",
                              type="tertiary", use_container_width=True, on_click=queue_about)

# 浮层先随 key 变化收起，这一轮再弹对话框，两个浮层不会同时出现。
if st.session_state.pop("about_pending", False):
    show_about()

# At root level Streamlit pins this input to the bottom and handles sidebar resizing.
prompt_input = None
if active_page == "chat":
    prompt_input = render_chat_composer(max_chars=security_options()["chat_max_input_chars"])

with private_area.container():
    # ----------------------------------------------------------------------
    # 1. 智能对话页面
    # ----------------------------------------------------------------------

    if active_page == "chat":
        if prompt_input and not st.session_state.get("chat_task"):
            if begin_chat(prompt_input):
                st.rerun()
            st.toast("请输入一个具体问题")
        if not st.session_state.chat_messages and not st.session_state.conversation_id:
            username = escape(st.session_state.auth_user['username'])
            st.html(f'<div class="chat-welcome"><h1>你好，{username}</h1><p>{TAGLINE}</p></div>')
        # The history renderer owns its keyed container and viewport guard.
        render_chat_history()

    # ----------------------------------------------------------------------
    # 2. 知识库管理页面
    # ----------------------------------------------------------------------

    if active_page == "knowledge":
        render_knowledge_page(st.session_state.auth_user, queued_indexing=queued_indexing)

    # ----------------------------------------------------------------------
    # 3. 岗位匹配页面 (支持 SSE 节点进度流、断点恢复与 Human-in-the-loop)
    # ----------------------------------------------------------------------

    if active_page == "match":
        career_header("match", "求职准备")
        step_area = st.empty()
        step_area.html(match_stepper(3 if st.session_state.get("match_report") or st.session_state.get("match_paused") else 1))
        delete_notice = st.session_state.pop("match_delete_notice", None)
        if delete_notice:
            st.success(delete_notice)

        # ==================================================================
        # 任务历史记录与断点恢复控制台
        # ==================================================================
        history_runs, all_documents = fetch_match_context()

        ready_documents = [d for d in all_documents if d.get("status") == "ready"]
        resume_documents = [
            d for d in ready_documents if d.get("document_type") == "resume"
        ]
        job_documents = [
            d for d in ready_documents if d.get("document_type") == "job_description"
        ]

        if not resume_documents:
            empty_state("先准备一份简历", "在知识库上传简历后，即可结合岗位要求分析优势、差距与改进方向。")
            st.button("前往知识库", key="match_open_knowledge", on_click=select_page, args=("knowledge",))
        else:
            has_report = bool(st.session_state.get("match_report") or st.session_state.get("match_paused"))
            if not has_report:
                render_match_setup(resume_documents=resume_documents, job_documents=job_documents,
                                   ready_documents=ready_documents,
                                   on_run=lambda **values: _run_match_flow(**values, step_area=step_area),
                                   on_switch=_switch_to_direct_jd_input, step_area=step_area)
            # The form moves under the report once a report exists; see the
            # "重新匹配" action in the report heading.

        # ==================================================================
        # 人机协同 (Human-in-the-loop) 交互卡片
        # ==================================================================
        _continue_nonblocking_review()
        if st.session_state.get("match_paused"):
            st.divider()
            st.warning("**报告尚未通过自动校验，请查看下方“报告校验”信息；可填写修改意见重新评估。**")

            pre_report = st.session_state.get("preliminary_report") or {}
            if pre_report:
                score_val = pre_report.get("total_score")
                level_val = pre_report.get("match_level", "待评定")
                if score_val is not None:
                    st.info(f"**当前评估总分：{score_val} 分** ｜ 匹配等级：{level_val}")
                with st.expander("查看待审核的匹配报告", expanded=True):
                    show_match_report(pre_report)

            feedback_col, action_col, cancel_col = st.columns([3, 1, 1])
            with feedback_col:
                human_feedback_text = st.text_input(
                    "人工修正意见（可选）",
                    placeholder="例如：请根据简历项目经历重新核对技能匹配，并说明缺少的证据。留空表示接受当前报告。",
                    max_chars=security_options()["feedback_max_input_chars"],
                )
                st.caption("填写意见后会重新生成并校验；留空提交表示人工接受当前报告，原有校验提示仍会保留。")

            with action_col:
                st.write("")  # 垂直对齐占位
                st.write("")
                confirm_resume = st.button(
                    "提交审核",
                    type="primary",
                    use_container_width=True,
                )

            with cancel_col:
                st.write("")
                st.write("")
                if st.button("稍后处理", use_container_width=True):
                    st.session_state["match_paused"] = False
                    st.session_state.pop("preliminary_report", None)
                    st.session_state.pop("match_thread_id", None)
                    st.rerun()

            if confirm_resume:
                thread_id = st.session_state["match_thread_id"]

                review_stage = "正在根据审核意见重新评估…" if human_feedback_text.strip() else "正在保存人工确认…"
                with st.status(review_stage, expanded=True) as resume_box:

                    update_progress = match_progress_updates(resume_box, resuming=True)

                    try:
                        for event_type, data in stream_match_resume_api(
                                thread_id=thread_id,
                                human_feedback=human_feedback_text.strip() or None,
                        ):
                            update_progress(event_type, data)
                            if event_type == "resume":
                                resume_box.write(f"**[System]** {data.get('message')}")

                            # 公开资料查询提示由前端展示，结构化报告统一排版。
                            elif event_type == "token":
                                node = data.get("node")
                                if node == "match_agent":
                                    resume_box.markdown(data.get("content", ""))

                            elif event_type == "node_update":
                                node = data.get("node")
                                msg = data.get("message", "")
                                status = data.get("status")

                                if node == "match_agent":
                                    resume_box.write(msg)
                                elif node == "verify_agent":
                                    if status == "passed":
                                        resume_box.write(msg)
                                    elif data.get("nonblocking"):
                                        resume_box.info(msg)
                                    else:
                                        feedback = data.get("feedback", "")
                                        resume_box.warning(msg)
                                        if feedback:
                                            resume_box.caption(f"校验说明：{feedback}")

                            elif event_type == "interrupt":
                                st.session_state["match_paused"] = True
                                st.session_state["preliminary_report"] = data.get("current_report")
                                resume_box.update(label="重新校验仍未通过，请再次审核", state="complete", expanded=True)
                                st.rerun()

                            elif event_type == "complete":
                                report = data.get("report")
                                if report:
                                    st.session_state["match_report"] = report
                                    st.session_state["match_paused"] = False
                                    resume_box.update(
                                        label=data.get("message") or "匹配报告已生成",
                                        state="complete",
                                        expanded=False,
                                    )
                                    st.rerun()

                            elif event_type == "error":
                                resume_box.error(f"恢复失败：{data.get('message')}")
                                resume_box.update(
                                    label="校验异常",
                                    state="error",
                                    expanded=True,
                                )
                                break

                    except APIError as exc:
                        st.error(str(exc))
                        resume_box.update(
                            label="请求失败",
                            state="error",
                            expanded=True,
                        )

        # 渲染匹配完成的报告
        match_report = st.session_state.get("match_report")
        if match_report and not st.session_state.get("match_paused"):
            # No divider here: the gap from the page title must match the
            # setup state, where the card follows the heading directly.
            show_match_report(
                match_report,
                actions=report_next_actions,
                menu=report_menu,
                on_rematch=lambda: st.button(
                    "重新匹配", key="match_rematch_toggle", type="secondary",
                    icon=":material/restart_alt:", use_container_width=True,
                    help="换一份简历或岗位要求，重新分析一次",
                    on_click=_toggle_rematch,
                ),
            )
            if st.session_state.get("match_rematch_open"):
                with st.container(key="match_rematch_panel"):
                    render_match_setup(
                        resume_documents=resume_documents, job_documents=job_documents,
                        ready_documents=ready_documents,
                        on_run=lambda **values: _run_match_flow(**values, step_area=step_area),
                        on_switch=_switch_to_direct_jd_input, step_area=step_area,
                    )
        render_match_history(history_runs, all_documents, on_delete=_confirm_delete_match_run)
        render_match_strategy(st.session_state.auth_user)

        if st.session_state.pop("reveal_match_report", False):
            # Trusted presentation code only; never interpolate report/user text here.
            st.html("""<script>requestAnimationFrame(() => requestAnimationFrame(() => {
                document.querySelector('[data-testid="stMain"]')?.scrollTo({top: 0,
                    behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth'});
            }));</script>""", unsafe_allow_javascript=True)

    # ----------------------------------------------------------------------
    # 4. 面试准备页面
    # ----------------------------------------------------------------------

    if active_page == "interview":
        career_header("interview", "面试准备")
        with st.container(key="interview_tabs"):
            practice_tab, questions_tab = st.tabs(["模拟面试", "面试题库"])
        with practice_tab:
            render_mock_interview_panel()
        with questions_tab:
            render_interview_panel(open_match=open_match_page)

    # ----------------------------------------------------------------------
    # 5. 学习计划页面
    # ----------------------------------------------------------------------

    if active_page == "learning":
        career_header("learning", "学习计划")

        render_learning_panel(open_match=open_match_page)

    # ----------------------------------------------------------------------
    # 6. 评测页面（仅管理员）
    # ----------------------------------------------------------------------

    if active_page == "credits":
        render_credits_page()

    if active_page == "credit_admin":
        render_credit_admin_page()

    if active_page == "evaluation":
        render_evaluation_page()
