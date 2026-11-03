"""Local evaluation controls; parameter edits never start or reload experiments."""
from datetime import datetime
from typing import Any

import streamlit as st
from streamlit.components.v1 import html as render_html_component

from career_ui.api import APIError
from career_ui.config import SEARCH_MODE_NAMES
from career_ui.endpoints import (
    get_evaluation_datasets,
    get_evaluation_report_html,
    list_evaluation_experiments,
    start_evaluation_experiment,
)
from career_ui.fragments import fragment_data, invalidate_fragment_data
from career_ui.render import empty_state, page_header


def _refresh_reads():
    invalidate_fragment_data("evaluation_datasets")
    invalidate_fragment_data("evaluation_experiments")


def _close_report():
    st.session_state["show_report_html"] = None


@st.fragment
def render_evaluation_page():
    page_header("检索评测", "比较不同检索方案，衡量回答质量与证据支持程度。", eyebrow="管理员工作台")
    with st.expander("评测范围与运行说明"):
        st.caption("仅检索当前账号的就绪文档；各配置复用同一批文档和现有切块，切块参数变化需先建立对应索引。")

    st.session_state.setdefault("experiment_names", {})
    st.session_state.setdefault("variant_count", 0)
    st.session_state.setdefault("show_report_html", None)

    try:
        datasets = fragment_data("evaluation_datasets", get_evaluation_datasets)
        experiments = fragment_data("evaluation_experiments", list_evaluation_experiments)
    except APIError as exc:
        datasets = []
        experiments = []
        st.error(str(exc))

    experiment_title, refresh_col = st.columns([5, 1], vertical_alignment="center")
    experiment_title.subheader("实验列表")
    refresh_col.button("刷新状态", use_container_width=True, on_click=_refresh_reads)
    running_any = False
    if not experiments:
        empty_state("还没有评测实验", "选择数据集并创建实验后，在这里查看运行状态和结果报告。")
    for experiment in experiments:
        experiment_id = experiment["experiment_id"]
        status = experiment.get("status")
        name = st.session_state["experiment_names"].get(experiment_id, experiment_id[:8])
        with st.container():
            info_col, state_col = st.columns([3, 2], vertical_alignment="center")
            with info_col:
                st.markdown(f"**{name}**")
                st.caption(f"实验 ID：{experiment_id[:8]}…")
            with state_col:
                if status == "running":
                    running_any = True
                    st.info(f"进行中 · {int(experiment.get('progress', 0) * 100)}%")
                elif status == "completed":
                    st.success("已完成")
                elif status == "failed":
                    st.error("失败")
                else:
                    st.warning(str(status))
            if status == "running":
                st.progress(experiment.get("progress", 0.0))
            if experiment.get("error"):
                st.caption(f"失败原因：{experiment['error']}")
            if status == "completed" and experiment.get("report_path"):
                if st.button("查看报告", key=f"view-report-{experiment_id}", use_container_width=True):
                    try:
                        st.session_state["show_report_html"] = get_evaluation_report_html(experiment["report_path"])
                    except APIError as exc:
                        st.error(str(exc))
    if running_any:
        st.caption("有实验正在运行，点击「刷新状态」更新进度。")

    if st.session_state.get("show_report_html"):
        st.divider()
        report_col, close_col = st.columns([5, 1])
        with report_col:
            st.subheader("报告预览")
        with close_col:
            st.write("")
            st.button("关闭报告", use_container_width=True, on_click=_close_report)
        render_html_component(st.session_state["show_report_html"], height=900, scrolling=True)
        st.download_button(
            "下载报告 HTML",
            data=st.session_state["show_report_html"],
            file_name="evaluation_report.html",
            mime="text/html", on_click="ignore",
        )


    def evaluation_config_form(prefix: str, default_name: str) -> dict[str, Any]:
        """渲染一个评测配置（基线或变体），返回与后端 ExperimentConfig 对齐的字典。"""
        name_col, mode_col = st.columns(2)
        config_name = name_col.text_input("配置名称", value=default_name, key=f"{prefix}-name")
        search_mode = mode_col.selectbox(
            "检索策略",
            options=["hybrid", "dense", "bm25"],
            key=f"{prefix}-mode",
            format_func=lambda value: SEARCH_MODE_NAMES[value],
        )
        top_col, rerank_col = st.columns(2)
        top_k = top_col.slider("检索返回数 Top-K", 1, 20, 5, key=f"{prefix}-topk")
        enable_reranker = rerank_col.toggle("启用重排序", value=True, key=f"{prefix}-rerank")
        rerank_top_k = st.slider(
            "重排序返回数", 1, 10, 5, key=f"{prefix}-rtopk", disabled=not enable_reranker,
        )
        if enable_reranker:
            st.caption(f"重排后最多返回 {min(top_k, rerank_top_k)} 条上下文。")
        enable_reflection = st.toggle("启用反思修正", value=False, key=f"{prefix}-reflect")
        max_iterations = st.slider(
            "反思轮数", 1, 5, 2, key=f"{prefix}-iters", disabled=not enable_reflection,
        )
        return {
            "name": config_name.strip() or default_name,
            "search": {
                "top_k": top_k,
                "search_mode": search_mode,
                "enable_reranker": enable_reranker,
                "reranker_top_k": rerank_top_k,
            },
            "reflection": {
                "enable_reflection": enable_reflection,
                "max_iterations": max_iterations,
            },
        }


    st.subheader("新建实验")
    if not datasets:
        st.warning("评测目录（backend/app/evaluation/）下暂无可用数据集，请先放置 JSON 数据集")
    else:
        by_filename = {item["filename"]: item for item in datasets}
        if st.session_state.get("evaluation_dataset") not in by_filename:
            st.session_state["evaluation_dataset"] = next(iter(by_filename))
        dataset_filename = st.selectbox(
            "测试数据集",
            options=list(by_filename), key="evaluation_dataset",
            format_func=lambda filename: f"{by_filename[filename]['name']}（{by_filename[filename]['case_count']} 条）",
            help=datasets[0]["description"] if len(datasets) == 1 else None,
        )
        dataset = by_filename[dataset_filename]
        name_col, concurrency_col, timeout_col = st.columns([2, 1, 1])
        st.session_state.setdefault("exp-name", f"exp_{datetime.now().strftime('%m%d_%H%M')}")
        experiment_name = name_col.text_input(
            "实验名称",
            key="exp-name",
        )
        max_concurrency = concurrency_col.slider("并发数", 1, 20, 5, key="exp-concurrency")
        timeout_seconds = timeout_col.slider("单查询超时（秒）", 10, 600, 120, step=10, key="exp-timeout")

        with st.expander("基线配置", expanded=True):
            baseline_config = evaluation_config_form("baseline", "baseline")

        variant_count = st.slider("对比变体数量（不含基线）", 0, 3, key="variant_count")
        variant_configs = []
        for i in range(variant_count):
            with st.expander(f"对比变体 {i + 1}"):
                variant_configs.append(evaluation_config_form(f"variant-{i + 1}", f"variant_{i + 1}"))

        if st.button("启动评测实验", type="primary", use_container_width=True):
            safe_name = experiment_name.strip() or f"exp_{datetime.now().strftime('%m%d_%H%M')}"
            config = {
                "experiment_name": safe_name,
                "baseline": baseline_config,
                "variants": variant_configs,
                "test_dataset_path": dataset["filename"],
                "max_concurrency": max_concurrency,
                "timeout_seconds": timeout_seconds,
            }
            try:
                created = start_evaluation_experiment(config)
                st.session_state["experiment_names"][created["experiment_id"]] = safe_name
                invalidate_fragment_data("evaluation_experiments")
                st.success(f"实验已启动：{safe_name}")
                st.rerun(scope="fragment")
            except APIError as exc:
                st.error(str(exc))
