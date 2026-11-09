"""Knowledge page panels rerun independently; forms batch changes until submission."""
from __future__ import annotations

import time
import mimetypes
from pathlib import Path

import streamlit as st

from career_ui.api import APIError, security_options
from career_ui.config import DOCUMENT_TYPE_NAMES, SEARCH_MODE_NAMES
from career_ui.documents import document_upload_time
from career_ui.file_cards import document_is_processing, file_card_header
from career_ui.endpoints import (
    create_job_description,
    delete_document,
    download_document,
    get_document_details,
    get_document_statuses,
    get_document_page,
    get_knowledge_items,
    get_knowledge_status,
    search_documents,
    rename_document,
    retry_document,
    upload_document,
    publish_document,
)
from career_ui.render import (empty_state, open_job_editor, page_header, show_document_preview,
                              show_job_editor, show_search_results)
from career_ui.retrieval import knowledge_strategy, uses_ima
from career_ui.retrieval import render_index_progress, render_provider_choice


def invalidate_document_list():
    st.session_state["knowledge_documents_revision"] = st.session_state.get("knowledge_documents_revision", 0) + 1
    st.session_state.pop("knowledge_documents_cache", None)


def open_add_document_dialog(kind):
    st.session_state["knowledge_add_menu"] = False
    st.session_state["knowledge_dialog"] = kind


def close_knowledge_dialog():
    st.session_state.pop("knowledge_dialog", None)
    st.session_state.pop("knowledge_delete_target", None)
    st.session_state.pop("knowledge_delete_targets", None)
    st.session_state.pop("knowledge_document_target", None)
    st.session_state.pop("knowledge_rename_name", None)


def document_download_button(document, *, key, label="下载原文件"):
    # Capture this session's identity, never access session_state in the deferred
    # worker and never prefetch all originals merely to display a file list.
    token = st.session_state.get("access_token") or ""
    identifier = str(document["id"])
    st.download_button(label, data=lambda: download_document(identifier, token=token),
                       file_name=document["filename"],
                       mime=mimetypes.guess_type(document["filename"])[0] or "application/octet-stream",
                       key=key, icon=":material/download:", type="tertiary", on_click="ignore",
                       use_container_width=True)


def document_action_complete(message):
    invalidate_document_list()
    st.session_state["knowledge_document_notice"] = message
    close_knowledge_dialog()
    st.rerun(scope="app")


def file_size_label(size):
    if size is None:
        return "未知"
    return f"{size / 1024 / 1024:.2f} MB" if size >= 1024 * 1024 else f"{size / 1024:.1f} KB"


@st.dialog("文件详情", width="small", on_dismiss=close_knowledge_dialog)
def document_details_dialog(document):
    try:
        detail = get_document_details(document["id"])
    except APIError as exc:
        st.error(str(exc))
        return
    st.text(detail["filename"])
    fields = [
        ("文档类型", DOCUMENT_TYPE_NAMES.get(detail.get("document_type"), "文件")),
        ("文件大小", file_size_label(detail.get("size_bytes"))),
        ("文件格式", Path(detail["filename"]).suffix.lstrip(".").upper()),
        ("上传时间", document_upload_time(detail)),
        ("处理状态", {"ready": "可用", "failed": "处理失败", "processing": "处理中"}.get(detail.get("status"), "未知")),
    ]
    with st.container(key="knowledge_document_metadata"):
        for title, content in fields:
            label, value = st.columns([1, 2], vertical_alignment="center")
            label.caption(title)
            value.text(content)
    if detail.get("error_message"):
        st.warning(detail["error_message"])
    elif detail.get("status") == "ready" and not detail.get("preview_available"):
        st.caption("这份历史文件未保存可预览的正文，仍可下载原文件。")
    document_download_button(detail, key="knowledge_detail_download")


@st.dialog("重命名文件", width="small", on_dismiss=close_knowledge_dialog)
def rename_document_dialog(document):
    suffix = Path(document["filename"]).suffix
    st.session_state.setdefault("knowledge_rename_name", document["filename"][:-len(suffix)] if suffix else document["filename"])
    with st.form("knowledge_rename_form", border=False):
        name = st.text_input("文件名称", key="knowledge_rename_name", max_chars=200 - len(suffix))
        st.caption(f"扩展名 {suffix} 保持不变；重命名不会重新解析或扣除积分。")
        submitted = st.form_submit_button("保存名称", type="primary", use_container_width=True)
    if submitted:
        if not name.strip():
            st.error("请输入文件名称")
            return
        try:
            result = rename_document(document["id"], name.strip() + suffix)
        except APIError as exc:
            st.error(str(exc))
        else:
            document_action_complete(f"已重命名为：{result['filename']}")


@st.dialog("重试处理", width="small", on_dismiss=close_knowledge_dialog)
def retry_document_dialog(document):
    st.text(document["filename"])
    if document.get("error_message"):
        st.warning(document["error_message"])
    st.caption("将使用原文件重新解析，文件编号不变。扫描页可能调用 OCR 并按实际模型用量扣除积分；原文件始终保留。")
    if st.button("开始重试", key="knowledge_confirm_retry", type="primary", use_container_width=True):
        try:
            with st.spinner("正在重新处理文件，请稍候…"):
                retry_document(document["id"])
        except APIError as exc:
            invalidate_document_list()
            st.error(str(exc))
        else:
            document_action_complete("已提交重新处理，请在文件列表查看进度")


def show_document_action_dialog(action, document):
    st.session_state["knowledge_dialog"] = action
    st.session_state["knowledge_document_target"] = document
    {"details": document_details_dialog, "rename": rename_document_dialog,
     "retry": retry_document_dialog}[action](document)


def set_document_selection(identifiers, selected):
    for identifier in identifiers:
        st.session_state[f"knowledge_selected_file_{identifier}"] = selected


def toggle_document_management():
    st.session_state["knowledge_bulk_mode"] = not st.session_state.get("knowledge_bulk_mode", False)


@st.fragment
def render_ima_library():
    description, action = st.columns([3, 1], vertical_alignment="center")
    description.markdown("**共享知识资料**")
    action.link_button("打开 ima", "https://ima.qq.com/", use_container_width=True)
    st.caption("共享资料在 ima 中维护；本地上传文件仅当前账号可用，不会自动上传。")
    try:
        library = get_knowledge_status()
        st.markdown(f"**已连接：{library.get('name', 'ima 知识库')}**")
        with st.expander("查看 ima 中的资料"):
            st.session_state.setdefault("ima_items_cursor", "")
            if st.button("刷新资料列表", key="ima_refresh"):
                st.session_state.ima_items_cursor = ""
            page = get_knowledge_items(st.session_state.ima_items_cursor)
            for item in page.get("items", []):
                st.text(item.get("title", "未命名资料"))
            if not page.get("items"):
                st.info("暂无资料，请先在 ima 中向该知识库添加内容。")
            if not page.get("is_end", True) and page.get("next_cursor"):
                if st.button("下一页", key="ima_next_page"):
                    st.session_state.ima_items_cursor = page["next_cursor"]
                    st.rerun(scope="fragment")
    except APIError as exc:
        st.warning(str(exc))


def render_upload(*, ima_mode, queued_indexing, is_admin):
    notice = st.session_state.pop("upload_notice", None)
    if notice:
        (st.info if notice["kind"] == "dedup" else st.success)(notice["text"])
    types = ["resume", "job_description", "knowledge"]
    # File selection and document-type changes stay in the browser until the form is submitted.
    with st.form("knowledge_upload_form", border=False):
        document_type = st.selectbox(
            "文档类型", options=types, format_func=DOCUMENT_TYPE_NAMES.get, key="knowledge_upload_type",
            help="上传默认私有。只有管理员能将知识资料另行发布到公共知识库。",
        )
        file = st.file_uploader(
            "选择文档文件", type=["pdf", "docx", "xlsx", "txt", "md"],
            max_upload_size=security_options()["max_upload_size_mb"],
            key=f"knowledge_uploader_{st.session_state.get('uploader_nonce', 0)}",
            help="支持 PDF、DOCX、XLSX、TXT 和 Markdown（.md）格式",
        )
        submitted = st.form_submit_button(
            "上传文件",
            key="knowledge_upload_submit", type="primary", use_container_width=True,
        )
    if not submitted:
        return
    if file is None:
        st.info("请先选择要上传的文件")
        return
    try:
        with st.spinner("正在上传原文件…"):
            result = upload_document(file, document_type)
        document = result.get("document") or {}
        selection_key = {"resume": "match_resume_document_id", "job_description": "match_job_document_id"}.get(
            document_type,
        )
        if selection_key and document.get("id"):
            st.session_state[selection_key] = str(document["id"])
        deduplicated = result.get("deduplicated")
        st.session_state["upload_notice"] = {
            "kind": "dedup" if deduplicated else "new",
            "text": (f"这份内容已上传过：{document.get('filename', file.name)}，本次未重复处理。"
                     if deduplicated else f"文件已保存：{file.name}，后台处理进度会自动更新。"),
        }
        st.session_state["uploader_nonce"] = st.session_state.get("uploader_nonce", 0) + 1
        invalidate_document_list()
        close_knowledge_dialog()
        st.rerun(scope="app")
    except APIError as exc:
        st.error(str(exc))


@st.dialog("上传文件", width="small", on_dismiss=close_knowledge_dialog)
def upload_dialog(*, ima_mode, queued_indexing, is_admin):
    st.caption("上传后安全解析并保存到你的资料空间。")
    render_upload(ima_mode=ima_mode, queued_indexing=queued_indexing, is_admin=is_admin)


@st.dialog("粘贴岗位描述", width="large", on_dismiss=close_knowledge_dialog)
def job_description_dialog():
    st.caption("粘贴完整招聘信息即可，公司名称和岗位名称都可以不填。")
    with st.form("job_description_editor", border=False):
        company, role = st.columns(2)
        company_name = company.text_input("公司名称（选填）", max_chars=100, key="jd_editor_company",
                                          placeholder="例如：某某科技")
        job_title = role.text_input("岗位名称（选填）", max_chars=100, key="jd_editor_title",
                                    placeholder="例如：AI Agent 开发实习生")
        content = st.text_area("岗位要求", height=340, max_chars=security_options()["jd_max_input_chars"],
                               key="jd_editor_content", placeholder="在这里粘贴岗位职责、任职要求、加分项等，保留原有换行…")
        st.caption("保存到你的个人资料库，之后可选择这份岗位描述进行匹配。")
        submitted = st.form_submit_button("保存到资料库", key="save_job_description", type="primary", use_container_width=True)
    if not submitted:
        return
    if not content.strip():
        st.warning("请先粘贴岗位要求正文")
        return
    try:
        with st.spinner("正在保存岗位描述…"):
            result = create_job_description(content, company_name=company_name, job_title=job_title)
    except APIError as exc:
        st.error(str(exc))
        return
    document = result["document"]
    st.session_state["match_job_document_id"] = str(document["id"])
    st.session_state["jd_source_choice"] = "已上传文档"
    for key in ("jd_editor_company", "jd_editor_title", "jd_editor_content"):
        st.session_state.pop(key, None)
    st.session_state["knowledge_focus_saved_job"] = True
    message = "相同的岗位描述已存在，已复用。" if result.get("deduplicated") else "岗位描述已保存，处理进度会自动更新。"
    document_action_complete(message)


@st.dialog("检索设置", width="small", on_dismiss=close_knowledge_dialog)
def retrieval_dialog(user, *, queued_indexing):
    st.caption(knowledge_strategy(user))
    render_provider_choice(user)
    if queued_indexing and not uses_ima(user):
        render_index_progress()
    if uses_ima(user):
        render_ima_library()


@st.dialog("删除文件", width="small", on_dismiss=close_knowledge_dialog)
def confirm_delete_document(document):
    documents = document if isinstance(document, list) else [document]
    st.write(f"确定删除以下 {len(documents)} 份文件？" if len(documents) > 1 else "确定删除这份文件？")
    for item in documents:
        st.text(item.get("filename", "未命名文档"))
    st.caption("文件及其检索索引将被删除，此操作无法撤销。已有匹配报告保留。")
    confirm, cancel = st.columns(2)
    if confirm.button("确认删除", key="confirm_document_delete", type="primary", use_container_width=True):
        failed, removed = [], []
        for item in documents:
            try:
                delete_document(item["id"])
                removed.append(item["id"])
            except APIError as exc:
                failed.append(item)
                st.error(f"{item['filename']}：{exc}")
        if removed:
            invalidate_document_list()
            st.session_state["knowledge_selection_reset"] = removed
            st.session_state["knowledge_document_notice"] = f"已移除 {len(removed)} 份文件"
        if not failed:
            close_knowledge_dialog()
            st.rerun(scope="app")
        elif removed:
            st.session_state["knowledge_delete_targets"] = failed
            st.session_state["knowledge_delete_target"] = None
            st.rerun(scope="app")
    if cancel.button("取消", key="cancel_document_delete", use_container_width=True):
        close_knowledge_dialog()
        st.rerun(scope="app")


@st.fragment
def render_search(*, ima_mode, queued_indexing):
    user = st.session_state.get("auth_user") or {}
    st.caption("搜索共享知识与自己的文件" if ima_mode else "搜索管理员发布的公共资料与自己的私有文件")
    result_scope = (user.get("id", user.get("username")), ima_mode, queued_indexing)
    if st.session_state.get("knowledge_search_result_scope") != result_scope:
        st.session_state.pop("search_results", None)
        st.session_state.pop("search_mode", None)
        st.session_state.pop("knowledge_search_result_params", None)
        st.session_state["knowledge_search_result_scope"] = result_scope
    query_column, action_column, filters_column = st.columns([6, 1.2, 1.2], vertical_alignment="bottom")
    with query_column:
        query = st.text_input("检索问题", placeholder="向资料提问，例如：我的项目经历能体现哪些架构能力？",
                              max_chars=security_options()["search_max_input_chars"],
                              key="knowledge_search_query", label_visibility="collapsed")
    with action_column:
        submitted = st.button("执行检索", key="knowledge_search_submit", type="primary", use_container_width=True)
    with filters_column.popover("筛选", icon=":material/tune:"):
        mode = "ima" if ima_mode else "hybrid"
        if not queued_indexing and not ima_mode:
            mode = st.selectbox("检索策略", options=["hybrid", "dense", "bm25"],
                                format_func=SEARCH_MODE_NAMES.get, key="knowledge_search_strategy")
        scope_column, count_column = st.columns(2)
        with scope_column:
            if st.session_state.get("knowledge_search_document_type") not in ("all", "resume", "job_description", "knowledge"):
                st.session_state["knowledge_search_document_type"] = "all"
            scope = st.selectbox("检索范围", options=["all", "resume", "job_description", "knowledge"],
                                         format_func=lambda value: "全部资料" if value == "all"
                                         else DOCUMENT_TYPE_NAMES[value], key="knowledge_search_document_type")
            document_type = None if scope == "all" else scope
        with count_column:
            top_k = st.slider("结果数量", min_value=1, max_value=10,
                              value=None if "knowledge_search_top_k" in st.session_state else 5,
                              key="knowledge_search_top_k")
        st.caption("ima 可查询共享资料，本地文件仅当前账号可用。" if ima_mode
                   else "检索公共知识资料与当前账号文件；简历和岗位要求始终私有。")
    # Filter widgets rerun this fragment without submitting a search. Results
    # belong to the exact submitted criteria, never to newly selected controls.
    result_params = (query.strip(), mode, document_type, top_k)
    stale_results = ("search_results" in st.session_state
                     and st.session_state.get("knowledge_search_result_params") != result_params)
    if stale_results:
        st.session_state.pop("search_results", None)
        st.session_state.pop("search_mode", None)
    if stale_results and not submitted:
        st.caption("检索条件已更新，请点击“执行检索”。")
    if submitted:
        # A failed new request must not leave a previous successful result
        # looking like the result of this attempt.
        st.session_state.pop("search_results", None)
        st.session_state.pop("search_mode", None)
        if not query.strip():
            st.info("请输入检索问题")
        else:
            try:
                with st.spinner(f"正在执行 {SEARCH_MODE_NAMES[mode]}..."):
                    results = search_documents(query=query, document_type=document_type, top_k=top_k, search_mode=mode)
                st.session_state["search_results"] = results
                st.session_state["search_mode"] = mode
                st.session_state["knowledge_search_result_params"] = result_params
            except APIError as exc:
                st.error(str(exc))
    results = st.session_state.get("search_results", [])
    if results:
        st.divider()
        st.subheader("检索结果")
        show_search_results(results, st.session_state.get("search_mode", "hybrid"))
    elif "search_results" in st.session_state:
        st.info("没有找到可读取的相关正文。可尝试关键词，并确认 ima 中已有资料且原文可访问。"
                if ima_mode else "没有检索到相关内容。")


def change_document_page(key, delta):
    page = max(1, st.session_state.get(key, 1) + delta)
    st.session_state[key] = page
    st.session_state[f"{key}_jump"] = page   # 让跳页输入框跟随上一页/下一页


def jump_document_page(key, pages):
    """跳到指定页；超出范围时夹到首/末页，输入非法值退回当前页。"""
    try:
        target = int(st.session_state.get(f"{key}_jump", 1))
    except (TypeError, ValueError):
        target = st.session_state.get(key, 1)
    st.session_state[key] = min(max(target, 1), pages)


def document_pager(result, key):
    if result['pages'] <= 1:
        return
    previous, label, jump, action, following = st.columns([1, 1.8, .9, .7, 1],
                                                          vertical_alignment='center')
    previous.button('上一页', key=key + '_previous', disabled=result['page'] <= 1,
                    on_click=change_document_page, args=(key, -1), use_container_width=True)
    label.caption(f"第 {result['page']} / {result['pages']} 页 · 共 {result['total']} 份")
    jump_key = f'{key}_jump'
    st.session_state.setdefault(jump_key, result['page'])
    jump.number_input('跳至页码', min_value=1, max_value=result['pages'],
                      step=1, key=jump_key, label_visibility='collapsed')
    action.button('跳转', key=f'{key}_jump_go', type='tertiary', use_container_width=True,
                  on_click=jump_document_page, args=(key, result['pages']))
    following.button('下一页', key=key + '_next', disabled=result['page'] >= result['pages'],
                     on_click=change_document_page, args=(key, 1), use_container_width=True)


@st.fragment(run_every=3)
def render_document_list(*, ima_mode):
    user = st.session_state.get("auth_user") or {}
    owner = user.get("id", user.get("username"))
    if st.session_state.get("knowledge_selection_owner") != owner:
        for key in list(st.session_state):
            if key.startswith("knowledge_selected_file_"):
                del st.session_state[key]
        st.session_state["knowledge_selection_owner"] = owner
        st.session_state["knowledge_bulk_mode"] = False
    title, manage, action = st.columns([4, 1.2, .9], vertical_alignment="center")
    title.write("文件列表")
    manage.button("完成管理" if st.session_state.get("knowledge_bulk_mode") else "批量管理",
                  key="knowledge_manage_documents", type="tertiary", on_click=toggle_document_management)
    refresh = action.button("刷新", key="knowledge_refresh_documents", icon=":material/refresh:", type="tertiary")
    notice = st.session_state.pop("knowledge_document_notice", None)
    if notice:
        st.success(notice)
    with st.container(key="knowledge_file_filters"):
        filter_column, type_column = st.columns([5, 1], vertical_alignment="center")
        filename_filter = filter_column.text_input("查找文件", placeholder="搜索文件名…", icon=":material/search:",
            key="knowledge_file_filter", label_visibility="collapsed")
        if st.session_state.get('knowledge_file_type') not in ('all', 'resume', 'job_description', 'knowledge'):
            st.session_state['knowledge_file_type'] = 'all'
        kind = type_column.selectbox("文件类型", ["all", "resume", "job_description", "knowledge"],
            format_func=lambda value: "全部类型" if value == "all" else DOCUMENT_TYPE_NAMES[value],
            key="knowledge_file_type", label_visibility="collapsed")
    filter_scope = (owner, filename_filter, kind)
    if st.session_state.get('knowledge_file_filter_scope') != filter_scope:
        st.session_state['knowledge_file_page'] = 1
        st.session_state['knowledge_file_page_jump'] = 1
        st.session_state['knowledge_file_filter_scope'] = filter_scope
    page = st.session_state.get('knowledge_file_page', 1)
    scope = (*filter_scope, page)
    # Session-only, owner-bound cache. Mutations invalidate it; explicit refresh
    # and cache expiry catch external changes without collapsing an open menu.
    for identifier in st.session_state.pop("knowledge_selection_reset", []):
        st.session_state.pop(f"knowledge_selected_file_{identifier}", None)
    revision = st.session_state.get("knowledge_documents_revision", 0)
    cache = st.session_state.get("knowledge_documents_cache")
    # Load only this page. Timed polls fetch only its active IDs, preserving controls.
    needs_load = refresh or cache is None or cache.get('scope') != scope or cache["revision"] != revision
    try:
        can_retry = refresh or cache is None or cache.get('scope') != scope or time.monotonic() >= cache.get("retry_at", 0)
        if needs_load and can_retry:
            result = get_document_page(page=page, query=filename_filter, document_type=kind)
            st.session_state['knowledge_file_page'] = result['page']
            scope = (*filter_scope, result['page'])
            documents = result['items']
            cache = {"owner": owner, 'scope': scope, 'pagination': result,
                     "revision": revision, "loaded_at": time.monotonic(), "items": documents}
            st.session_state["knowledge_documents_cache"] = cache
        elif not needs_load and can_retry and time.monotonic() - cache["loaded_at"] >= 2.5:
            active = {str(doc["id"]) for doc in cache["items"] if document_is_processing(doc)}
            if active:
                updates = {str(doc["id"]): doc for doc in get_document_statuses(sorted(active))}
                items = [{**doc, **updates.get(str(doc["id"]), {})} for doc in cache["items"]
                         if str(doc["id"]) not in active or str(doc["id"]) in updates]
                cache = {**cache, "loaded_at": time.monotonic(), "items": items,
                         "last_error": None, "poll_failures": 0, "retry_at": 0}
                st.session_state["knowledge_documents_cache"] = cache
        documents = cache["items"]
    except APIError as exc:
        if cache is None or cache.get('scope') != scope:
            st.error(str(exc))
            return
        failures = cache.get("poll_failures", 0) + 1
        cache = {**cache, "last_error": str(exc), "poll_failures": failures,
                 "retry_at": time.monotonic() + min(30, 3 * 2 ** min(failures - 1, 4))}
        st.session_state["knowledge_documents_cache"] = cache
        documents = cache["items"]
    if cache.get("last_error"):
        st.warning("状态暂时无法更新，仍显示上次加载的文件，稍后自动重试；也可点击刷新。")
    if not documents:
        empty_state("没有符合条件的文件" if filename_filter or kind != 'all' else "你的文件会显示在这里",
                    "试试其他名称或类型。" if filename_filter or kind != 'all' else "上传简历、岗位描述或知识资料后，可以随时查看与管理。")
        return
    st.caption(f"{cache['pagination']['total']} 份文件 · 最近上传优先")
    if not documents:
        st.caption("没有符合条件的文件，试试其他名称或类型。")
    selectable = [doc["id"] for doc in documents if doc.get("status") != "processing"]
    bulk_mode = st.session_state.get("knowledge_bulk_mode", False)
    # A filter change never leaves an invisible file selected for deletion.
    for key in list(st.session_state):
        if key.startswith("knowledge_selected_file_") and key.removeprefix("knowledge_selected_file_") not in selectable:
            st.session_state[key] = False
    if bulk_mode and documents:
        select_all, clear, remove = st.columns([1, 1, 3], vertical_alignment="center")
        select_all.button("全选本页", key="knowledge_select_all", type="tertiary",
                          on_click=set_document_selection, args=(selectable, True))
        clear.button("清空", key="knowledge_clear_selection", type="tertiary",
                     on_click=set_document_selection, args=(selectable, False))
        selected = [doc for doc in documents if st.session_state.get(f"knowledge_selected_file_{doc['id']}")]
        if remove.button(f"删除所选（{len(selected)}）", key="knowledge_batch_delete", disabled=not selected):
            st.session_state["knowledge_dialog"] = "delete"
            st.session_state["knowledge_delete_targets"] = selected
            confirm_delete_document(selected)
            return True
    with st.container(key="knowledge_file_grid"):
        for document in documents:
            if render_document_card(document, bulk_mode=bulk_mode):
                return True
    document_pager(cache['pagination'], 'knowledge_file_page')


def render_document_card(document, *, bulk_mode):
    with st.container(border=True, key=f"knowledge_file_card_{document['id']}"):
        filename, document_id = document.get("filename", "未命名文档"), document.get("id", "")
        status = document.get("status", "unknown")
        if bulk_mode:
            choice, content = st.columns([.5, 7], vertical_alignment="center")
            choice.checkbox(f"选择 {filename}", key=f"knowledge_selected_file_{document_id}",
                            disabled=status == "processing", label_visibility="collapsed")
            content.html(file_card_header(document))
        else:
            st.html(file_card_header(document))
        with st.container(key=f"knowledge_file_actions_{document_id}"):
            editable = document.get("document_type") == "job_description"
            preview, download, manage = st.columns(3, gap="small")
            if preview.button("预览", key=f"preview-document-{document_id}", icon=":material/visibility:",
                              disabled=status != "ready", use_container_width=True, type="tertiary"):
                show_document_preview(document)
            with download:
                document_download_button(document, key=f"download-document-{document_id}", label="下载")
            with manage.popover("管理", use_container_width=True):
                if document.get('document_type') == 'knowledge' and (st.session_state.get('auth_user') or {}).get('is_admin'):
                    public = document.get('visibility') == 'public'
                    if st.button('取消公共发布' if public else '发布为公共资料',
                                 key=f'publish-document-{document_id}', icon=':material/public:',
                                 disabled=status != 'ready', type='tertiary', use_container_width=True):
                        st.session_state['knowledge_dialog'] = 'publication'
                        st.session_state['knowledge_document_target'] = document
                        st.rerun(scope='app')
                if editable and st.button("编辑岗位信息", key=f"edit-document-{document_id}",
                                          icon=":material/edit_note:", disabled=status != "ready",
                                          type="tertiary", use_container_width=True):
                    open_job_editor(document_id)
                for action, label, icon in (("rename", "重命名", "edit"), ("details", "查看详情", "info")):
                    if st.button(label, key=f"{action}-document-{document_id}", icon=f":material/{icon}:",
                                 disabled=action == "rename" and status == "processing",
                                 type="tertiary", use_container_width=True):
                        show_document_action_dialog(action, document)
                        return True
                if status == "failed" and st.button("重试处理", key=f"retry-document-{document_id}",
                                                   icon=":material/refresh:", type="tertiary", use_container_width=True):
                    show_document_action_dialog("retry", document)
                    return True
                st.divider()
                if st.button("删除文件", key=f"delete-document-{document_id}", type="tertiary",
                             icon=":material/delete:", disabled=status == "processing", use_container_width=True):
                    st.session_state["knowledge_dialog"] = "delete"
                    st.session_state["knowledge_delete_target"] = document
                    confirm_delete_document(document)
                    return True


KNOWLEDGE_VIEWS = {"files": "我的文件", "public": "公共资料", "search": "知识检索"}


@st.fragment
def _knowledge_view_body(ima_mode: bool, queued_indexing: bool) -> None:
    """Switcher and panel share one fragment, so switching repaints this block
    only — the page header and navigation stay put."""
    view = st.session_state.get("knowledge_view", "files")
    if view not in KNOWLEDGE_VIEWS:
        view = "files"
    with st.container(key="knowledge_view_switch", horizontal=True, gap="small",
                      vertical_alignment="center"):
        for key, label in KNOWLEDGE_VIEWS.items():
            if st.button(label, key=f"knowledge_view_{key}",
                         type="secondary" if view == key else "tertiary"):
                st.session_state["knowledge_view"] = key
                st.rerun(scope="fragment")
    if view == "search":
        with st.container(key="knowledge_search_panel"):
            render_search(ima_mode=ima_mode, queued_indexing=queued_indexing)
    elif view == "public":
        render_public_library()
    else:
        with st.container(key="knowledge_files_panel"):
            st.session_state["knowledge_modal_opened"] = render_document_list(ima_mode=ima_mode)


@st.fragment
def render_knowledge_page(user, *, queued_indexing):
    # 弹窗由页面顶层渲染：列表 fragment 每 3 秒重跑，弹窗开在里面会被销毁。
    pending_editor = st.session_state.pop("job_editor_target", "")
    if pending_editor:
        show_job_editor({"id": pending_editor})
    if st.session_state.pop("knowledge_focus_saved_job", False):
        st.session_state["knowledge_view"] = "files"
        st.session_state["knowledge_file_type"] = "job_description"
        st.session_state["knowledge_file_filter"] = ""
    # Detach drafts from unmounted widgets when switching the local files/search view.
    for key in ("knowledge_file_filter", "knowledge_file_type", "knowledge_search_query",
                "knowledge_search_strategy", "knowledge_search_document_type", "knowledge_search_top_k"):
        if key in st.session_state:
            st.session_state[key] = st.session_state[key]
    is_admin = user.get("is_admin", False)
    ima_mode = uses_ima(user)
    with st.container(key="knowledge_toolbar"):
        heading, add, settings = st.columns([4.55, 1.2, .7], vertical_alignment="top")
        with heading:
            page_header("资料库", eyebrow="你的求职资料")
        with add.popover("添加资料", key="knowledge_add_menu", icon=":material/add:",
                         type="primary", use_container_width=True, on_change="rerun"):
            with st.container(key="knowledge_add_actions"):
                st.button("上传文件", key="knowledge_open_upload", icon=":material/upload_file:",
                          type="tertiary", use_container_width=True,
                          on_click=open_add_document_dialog, args=("upload",))
                st.caption("已有简历、岗位描述或资料文件")
                st.button("粘贴岗位", key="knowledge_open_jd_editor", icon=":material/edit_note:",
                          type="tertiary", use_container_width=True,
                          on_click=open_add_document_dialog, args=("job_description",))
                st.caption("复制招聘信息，无需先创建文件")
                if is_admin and not ima_mode:
                    st.button('批量上传公共资料', key='knowledge_open_batch', icon=':material/library_add:',
                              type='tertiary', use_container_width=True,
                              on_click=open_add_document_dialog, args=('batch',))
        if settings.button("设置", key="knowledge_open_settings", icon=":material/tune:", type="tertiary"):
            st.session_state["knowledge_dialog"] = "settings"
    notice = st.session_state.pop("upload_notice", None)
    if notice:
        st.success(notice["text"])
    result_scope = (user.get("id", user.get("username")), ima_mode, queued_indexing)
    if st.session_state.get("knowledge_search_result_scope") != result_scope:
        st.session_state.pop("search_results", None)
        st.session_state.pop("search_mode", None)
        st.session_state["knowledge_search_result_scope"] = result_scope
    _knowledge_view_body(ima_mode, queued_indexing)
    modal_opened = st.session_state.get("knowledge_modal_opened", False)
    dialog = st.session_state.get("knowledge_dialog")
    if dialog == 'batch' and is_admin:
        batch_upload_dialog()
    elif dialog == "upload":
        upload_dialog(ima_mode=ima_mode, queued_indexing=queued_indexing, is_admin=is_admin)
    elif dialog == "job_description":
        job_description_dialog()
    elif dialog == "settings":
        retrieval_dialog(user, queued_indexing=queued_indexing)
    elif dialog == "delete" and not modal_opened:
        targets = st.session_state.get("knowledge_delete_targets") or st.session_state.get("knowledge_delete_target")
        if targets:
            confirm_delete_document(targets)
    elif dialog in ("details", "rename", "retry") and not modal_opened and st.session_state.get("knowledge_document_target"):
        show_document_action_dialog(dialog, st.session_state["knowledge_document_target"])
    elif dialog == 'publication' and not modal_opened and st.session_state.get('knowledge_document_target'):
        publish_document_dialog(st.session_state['knowledge_document_target'])


@st.dialog('批量上传公共资料', width='large', on_dismiss=close_knowledge_dialog)
def batch_upload_dialog():
    from career_ui.api import request_api
    options = security_options()
    count_cap = options.get('document_batch_max_files', 200)
    file_cap = options.get('document_batch_file_max_mb', 10)
    total_cap = options.get('document_batch_total_max_mb', 100)
    files = st.file_uploader('选择资料', type=['md', 'txt', 'pdf', 'docx', 'xlsx'],
        accept_multiple_files=True, max_upload_size=file_cap, key='public_batch_files')
    st.caption(f'每篇最多 {file_cap} MB，每批最多 {count_cap} 篇、合计 {total_cap} MB。索引完成后对所有用户公开。')
    if not st.button('上传并发布', type='primary', disabled=not files, key='public_batch_submit'):
        return
    if len(files) > count_cap or sum(f.size for f in files) > total_cap * 1024**2:
        st.error('文件数量或总大小超过本批限制')
        return
    try:
        with st.spinner('正在接收资料…'):
            result = request_api('POST', '/api/documents/batch-upload',
                files=[('files', (f.name, f.getvalue(), f.type or 'application/octet-stream')) for f in files],
                data={'publish_when_ready': 'true'}, timeout=security_options().get('upload_total_timeout', 120))
        invalidate_document_list()
        st.success(f"已接收 {result['accepted']} 篇，后台正在解析和索引")
        for item in result['items']:
            if item['error']:
                st.error(f"{item['filename']}：{item['error']}")
    except APIError as exc:
        st.error(str(exc))


@st.dialog('公共资料发布', width='small', on_dismiss=close_knowledge_dialog)
def publish_document_dialog(document):
    published = document.get('visibility') == 'public'
    st.write(document.get('filename', '知识资料'))
    st.caption('取消发布后，其他用户将不能继续检索或下载；已生成的历史引用片段可能保留。' if published
               else '发布后，所有已登录用户都能检索、预览和下载这份知识资料。简历和岗位描述不可发布。')
    if st.button('确认取消发布' if published else '确认发布', key='confirm_publication', type='primary'):
        try:
            publish_document(document['id'], not published)
            document_action_complete('已取消发布' if published else '已发布到公共资料')
        except APIError as exc:
            st.error(str(exc))


@st.fragment
def render_public_library():
    search, refresh_column = st.columns([6, 1], vertical_alignment='center')
    query = search.text_input('查找公共资料', placeholder='搜索公共资料…', key='public_file_query',
                              label_visibility='collapsed', icon=':material/search:')
    refresh = refresh_column.button('刷新', key='public_files_refresh', type='tertiary', icon=':material/refresh:')
    owner = (st.session_state.get('auth_user') or {}).get('id')
    if st.session_state.get('public_file_scope') != (owner, query):
        st.session_state['public_file_page'] = 1
        st.session_state['public_file_page_jump'] = 1
        st.session_state['public_file_scope'] = (owner, query)
    page = st.session_state.get('public_file_page', 1)
    scope = (owner, query, page, st.session_state.get('knowledge_documents_revision', 0))
    cache = st.session_state.get('public_documents_cache')
    try:
        if refresh or not cache or cache['scope'] != scope or time.monotonic() - cache['loaded_at'] > 30:
            result = get_document_page(page=page, query=query, public=True)
            st.session_state['public_file_page'] = result['page']
            cache = {'scope': (owner, query, result['page'], scope[-1]), 'loaded_at': time.monotonic(), 'result': result}
            st.session_state['public_documents_cache'] = cache
        result = cache['result']
        documents = result['items']
    except APIError as exc:
        st.error(str(exc))
        return
    if not documents:
        empty_state('没有符合条件的资料' if query else '还没有公共资料', '')
        return
    st.caption(f"{result['total']} 份公共资料")
    with st.container(key='knowledge_public_grid'):
        for document in documents:
            with st.container(border=True, key=f'knowledge_file_card_public_{document["id"]}'):
                st.html(file_card_header(document))
                preview, download = st.columns(2)
                if preview.button('预览', key=f'public_preview_{document["id"]}', type='tertiary',
                                  icon=':material/visibility:', use_container_width=True):
                    show_document_preview(document)
                with download:
                    document_download_button(document, key=f'public_download_{document["id"]}', label='下载')
    document_pager(result, 'public_file_page')
