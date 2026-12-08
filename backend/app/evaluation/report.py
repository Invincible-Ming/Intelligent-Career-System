"""
HTML 报告生成器。
"""

from __future__ import annotations

import json
from html import escape
from typing import Any


def _safe_text(value):
    if isinstance(value, str):
        return escape(value)
    if isinstance(value, list):
        return [_safe_text(item) for item in value]
    if isinstance(value, dict):
        return {key: _safe_text(item) for key, item in value.items()}
    return value


class ReportGenerator:
    """HTML 报告生成器。"""

    def generate(
            self,
            report_data: dict[str, Any],
    ) -> str:
        """生成完整的 HTML 报告。"""

        report_data = _safe_text(report_data)
        html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>RAG 评测报告 - {report_data['experiment_name']}</title>
    <style>
        {self._get_styles()}
    </style>
</head>
<body>
    <div class="container">
        {self._render_header(report_data)}
        {self._render_reproducibility(report_data)}
        {self._render_summary(report_data)}
        {self._render_metrics_comparison(report_data)}
        {self._render_detailed_results(report_data)}
    </div>
    <script>
        {self._get_scripts()}
    </script>
</body>
</html>"""

        return html

    def _get_styles(self) -> str:
        """获取 CSS 样式。"""

        return """
        * {
            margin: 0;
            padding: 0;
            box-sizing: border-box;
        }

        body {
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
            background: #f5f7fa;
            color: #2c3e50;
            line-height: 1.6;
        }

        .container {
            max-width: 1400px;
            margin: 0 auto;
            padding: 20px;
        }

        .header {
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            color: white;
            padding: 40px;
            border-radius: 12px;
            margin-bottom: 30px;
            box-shadow: 0 4px 6px rgba(0, 0, 0, 0.1);
        }

        .header h1 {
            font-size: 32px;
            margin-bottom: 10px;
        }

        .header .meta {
            opacity: 0.9;
            font-size: 14px;
            overflow-wrap: anywhere;
        }

        .section {
            background: white;
            border-radius: 12px;
            padding: 30px;
            margin-bottom: 30px;
            box-shadow: 0 2px 4px rgba(0, 0, 0, 0.05);
        }

        .section-title {
            font-size: 24px;
            margin-bottom: 20px;
            color: #667eea;
            border-bottom: 2px solid #f0f0f0;
            padding-bottom: 10px;
        }

        .stats-grid {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
            gap: 20px;
            margin-bottom: 30px;
        }

        .stat-card {
            background: linear-gradient(135deg, #f5f7fa 0%, #c3cfe2 100%);
            padding: 20px;
            border-radius: 8px;
            text-align: center;
        }

        .stat-label {
            font-size: 14px;
            color: #666;
            margin-bottom: 8px;
        }

        .stat-value {
            font-size: 32px;
            font-weight: bold;
            color: #2c3e50;
        }

        .config-tabs {
            display: flex;
            gap: 10px;
            margin-bottom: 20px;
            border-bottom: 2px solid #f0f0f0;
        }

        .tab {
            padding: 12px 24px;
            cursor: pointer;
            border: none;
            background: transparent;
            font-size: 16px;
            color: #666;
            border-bottom: 3px solid transparent;
            transition: all 0.3s;
        }

        .tab:hover {
            color: #667eea;
        }

        .tab.active {
            color: #667eea;
            border-bottom-color: #667eea;
            font-weight: bold;
        }

        .tab-content {
            display: none;
        }

        .tab-content.active {
            display: block;
        }

        .metrics-table {
            width: 100%;
            border-collapse: collapse;
            margin-top: 20px;
        }

        .metrics-table th,
        .metrics-table td {
            padding: 12px;
            text-align: left;
            border-bottom: 1px solid #f0f0f0;
        }

        .metrics-table th {
            background: #f5f7fa;
            font-weight: 600;
            color: #2c3e50;
        }

        .metrics-table tr:hover {
            background: #f9fafb;
        }

        .metric-bar {
            height: 20px;
            background: #e0e0e0;
            border-radius: 10px;
            overflow: hidden;
            margin-top: 5px;
        }

        .metric-bar-fill {
            height: 100%;
            background: linear-gradient(90deg, #667eea 0%, #764ba2 100%);
            transition: width 0.5s;
        }

        .badge {
            display: inline-block;
            padding: 4px 12px;
            border-radius: 12px;
            font-size: 12px;
            font-weight: 600;
        }

        .badge-success {
            background: #d4edda;
            color: #155724;
        }

        .badge-danger {
            background: #f8d7da;
            color: #721c24;
        }

        .badge-warning {
            background: #fff3cd;
            color: #856404;
        }

        .test-result {
            background: #f9fafb;
            border-left: 4px solid #667eea;
            padding: 15px;
            margin-bottom: 15px;
            border-radius: 4px;
        }

        .test-result-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 10px;
        }

        .test-query {
            font-weight: 600;
            color: #2c3e50;
            flex: 1;
        }

        .test-metrics {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
            gap: 10px;
            margin-top: 10px;
        }

        .test-metric {
            background: white;
            padding: 8px;
            border-radius: 4px;
            font-size: 13px;
        }

        .test-metric-label {
            color: #666;
            font-size: 11px;
        }

        .test-metric-value {
            font-weight: bold;
            font-size: 16px;
            color: #667eea;
        }

        .answer-box {
            background: white;
            padding: 12px;
            border-radius: 4px;
            margin-top: 10px;
            font-size: 14px;
            line-height: 1.6;
        }

        .answer-label {
            font-weight: 600;
            color: #666;
            margin-bottom: 5px;
        }

        .comparison-chart {
            margin: 30px 0;
        }

        .chart-bar {
            margin-bottom: 15px;
        }

        .chart-label {
            font-size: 14px;
            color: #666;
            margin-bottom: 5px;
        }

        .chart-bars {
            display: flex;
            gap: 10px;
            align-items: center;
        }

        .chart-bar-item {
            flex: 1;
            position: relative;
        }

        .chart-bar-fill {
            height: 30px;
            background: linear-gradient(90deg, #667eea 0%, #764ba2 100%);
            border-radius: 4px;
            display: flex;
            align-items: center;
            justify-content: flex-end;
            padding: 0 10px;
            color: white;
            font-size: 12px;
            font-weight: bold;
        }

        .chart-config-name {
            font-size: 12px;
            color: #666;
            margin-top: 5px;
        }
        """

    def _get_scripts(self) -> str:
        """获取 JavaScript 脚本。"""

        return """
        // Tab 切换
        document.querySelectorAll('.tab').forEach(tab => {
            tab.addEventListener('click', () => {
                const targetId = tab.dataset.tab;
                
                // 更新 tab 激活状态
                document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
                tab.classList.add('active');
                
                // 更新内容显示
                document.querySelectorAll('.tab-content').forEach(content => {
                    content.classList.remove('active');
                });
                document.getElementById(targetId).classList.add('active');
            });
        });
        
        // 初始化第一个 tab
        const firstTab = document.querySelector('.tab');
        if (firstTab) {
            firstTab.click();
        }
        """

    def _render_header(
            self,
            report_data: dict[str, Any],
    ) -> str:
        """渲染页面头部。"""

        design_label = {
            'retrieval_ablation': '统一 RAG 引用策略的四组检索消融',
            'rerank_ablation': '重排两组消融（Hybrid 与 Hybrid+重排）',
            'wiki_ablation': '原文 Top-4 / 原文 Top-4＋按需 Wiki（总上限 4 条）',
            'topk_ablation': 'Top-4 / Top-6 引用条数对照',
        }.get(report_data.get('experiment_design'), '策略评测或对照')
        return f"""
        <div class="header">
            <h1>📊 RAG 评测报告</h1>
            <p>{report_data.get('dataset', {}).get('description', '')}</p>
            <div class="meta">
                <strong>实验名称：</strong>{report_data['experiment_name']} |
                <strong>实验 ID：</strong>{report_data['experiment_id']} |
                <strong>实验设计：</strong>{design_label} |
                <strong>生成时间：</strong>{report_data['timestamp']}
                | <strong>评测文档数：</strong>{report_data.get('retrieval_scope', {}).get('document_count', '未记录')}
                | <strong>范围：</strong>{'公共资料' if report_data.get('retrieval_scope', {}).get('document_scope') == 'public' else '当前账号文件'}
                | <strong>评测引擎：</strong>{report_data.get('evaluator', {}).get('backend', 'legacy-custom')}
                  {report_data.get('evaluator', {}).get('version', '')}
                | <strong>评分模型：</strong>{report_data.get('evaluator', {}).get('chat_model', '未记录')}
                | <strong>向量模型：</strong>{report_data.get('evaluator', {}).get('embedding_model', '未记录')}
                | <strong>断点续跑：</strong>{'是（耗时仅计本轮执行）' if report_data.get('resume', {}).get('enabled') else '否'}
                | <strong>问答提示词：</strong>{report_data.get('evaluator', {}).get('answer_prompt_version', '未记录')}
                | <strong>反思提示词：</strong>{report_data.get('evaluator', {}).get('reflection_prompt_version', '未记录')}
                | <strong>评测快照：</strong>{(report_data.get('reproducibility') or {}).get('fingerprint', '旧报告未记录')}
                | <strong>题库文件：</strong>{((report_data.get('reproducibility') or {}).get('dataset') or {}).get('file_sha256', '未记录')}
                | <strong>资料快照：</strong>{((report_data.get('reproducibility') or {}).get('corpus') or {}).get('fingerprint') or '未记录'}
            </div>
            <p>{(report_data.get('reproducibility') or {}).get('scope', '')}</p>
        </div>
        """

    def _render_reproducibility(self, report_data):
        snapshot = report_data.get('reproducibility')
        if not snapshot:
            return ''
        artifact_rows = ''.join('<li>' + name + '：' + (row.get('digest') or '未取得模型清单摘要') + '</li>'
            for name, row in sorted(snapshot.get('local_artifacts', {}).items()))
        encoded = escape(json.dumps(snapshot, ensure_ascii=False, indent=2))
        return ('<section class="section"><h2 class="section-title">本次评测快照</h2>'
            '<p>摘要用于核对运行版本；本地清单不能证明实际加载权重，云模型也可能由提供商更新。</p>'
            '<ul>' + artifact_rows + '</ul><details><summary>查看配置与版本摘要</summary>'
            '<pre style="white-space:pre-wrap;overflow-wrap:anywhere">' + encoded + '</pre></details></section>')

    def _render_summary(
            self,
            report_data: dict[str, Any],
    ) -> str:
        """渲染总体摘要。"""

        dataset = report_data["dataset"]
        configs = report_data["configs"]

        total_tests = dataset["size"] * len(configs)
        total_success = sum(
            c["summary"]["success"]
            for c in configs
        )
        total_failure = sum(
            c["summary"]["failure"]
            for c in configs
        )

        success_rate = (
            (total_success / total_tests * 100)
            if total_tests > 0
            else 0
        )

        return f"""
        <div class="section">
            <h2 class="section-title">📈 总体摘要</h2>
            <div class="stats-grid">
                <div class="stat-card">
                    <div class="stat-label">测试配置数</div>
                    <div class="stat-value">{len(configs)}</div>
                </div>
                <div class="stat-card">
                    <div class="stat-label">测试样本数</div>
                    <div class="stat-value">{dataset['size']}</div>
                </div>
                <div class="stat-card">
                    <div class="stat-label">成功测试</div>
                    <div class="stat-value" style="color: #27ae60;">{total_success}</div>
                </div>
                <div class="stat-card">
                    <div class="stat-label">失败测试</div>
                    <div class="stat-value" style="color: #e74c3c;">{total_failure}</div>
                </div>
                <div class="stat-card">
                    <div class="stat-label">成功率</div>
                    <div class="stat-value" style="color: #667eea;">{success_rate:.1f}%</div>
                </div>
            </div>
        </div>
        """

    def _render_metrics_comparison(
            self,
            report_data: dict[str, Any],
    ) -> str:
        """渲染指标对比。"""

        design = report_data.get('experiment_design')
        if design in {'wiki_ablation', 'topk_ablation'}:
            return self._render_citation_comparison(report_data['wiki_comparison'], wiki=design == 'wiki_ablation')

        configs = report_data["configs"]

        metrics_html = ""

        metric_names = [
            ("context_precision", "Context Precision", "检索精度"),
            ("context_recall", "Context Recall", "检索召回"),
            ("faithfulness", "Faithfulness", "忠实度"),
            ("answer_relevancy", "Answer Relevancy", "答案相关性"),
            ("answer_similarity", "Answer Similarity", "答案相似度"),
            ("reference_context_coverage", "Reference Context Coverage", "参考片段覆盖率（自研）"),
        ]

        for metric_key, metric_name_en, metric_name_cn in metric_names:
            chart_bars = ""

            for config in configs:
                score = config["metrics"].get(metric_key, 0)
                stats = (config.get("metric_stats") or {}).get(metric_key) or {}
                sample_note = (f"n={stats.get('n')}/{stats.get('total')}"
                               if stats.get("n") is not None else "")
                width_percent = score * 100

                chart_bars += f"""
                <div class="chart-bar-item">
                    <div class="chart-bar-fill" style="width: {width_percent}%;">
                        {score:.3f}
                    </div>
                    <div class="chart-config-name">{config['name']}
                        <span class="muted">{sample_note}</span></div>
                </div>
                """

            metrics_html += f"""
            <div class="chart-bar">
                <div class="chart-label">{metric_name_cn} ({metric_name_en})</div>
                <div class="chart-bars">
                    {chart_bars}
                </div>
            </div>
            """

        return f"""
        <div class="section">
            <h2 class="section-title">📊 指标对比</h2>
            <div class="comparison-chart">
                {metrics_html}
            </div>
        </div>
        """

    def _render_citation_comparison(self, comparison, *, wiki):
        count = comparison['paired_cases']
        title = 'Wiki 对照指标' if wiki else 'Top-4 / Top-6 对照指标'
        wiki_column = '<th>触发 Wiki 的题数</th><th>合并的 Wiki 命中</th>' if wiki else ''

        def ratio(numerator, denominator):
            return f'{numerator / denominator:.2%}（{numerator}/{denominator}）' if denominator else '—'

        def seconds(value):
            return f'{value / 1000:.2f} 秒' if value is not None else '—'

        rows = ''.join(f"<tr><th>{group['name']}</th><td>{ratio(group['evidence_hits'], count)}</td>"
                       f"<td>{ratio(group['supported'], group['cited'])}</td><td>{seconds(group['p50_ms'])}</td>"
                       f"<td>{seconds(group['p95_ms'])}</td>"
                       + (f"<td>{group['wiki_queries']}</td><td>{group['merged_wiki_hits']}</td>" if wiki else '') + "</tr>"
                       for group in comparison['groups'])
        misses = ''.join(f"<li>{case.get('case_id') or ''} {case['query']} · {case.get('source_article') or ''}</li>"
                         for case in comparison['missed_by_both'])
        gained = '、'.join(filter(None, comparison.get('gained_evidence', []))) or '无'
        lost = '、'.join(filter(None, comparison.get('lost_evidence', []))) or '无'
        return f'''<section class="section"><h2 class="section-title">{title}</h2>
            <p>共同成功题 {count}/{comparison['total_cases']}。引用准确性由模型核对摘录对对应说法的支持程度。
            首字延迟使用同题共享的原文检索耗时，加上各组的证据准备与模型流式首字耗时。</p>
            <table class="metrics-table"><thead><tr><th>方案</th><th>参考证据命中率</th><th>引用准确性</th>
            <th>首字延迟 P50</th><th>首字延迟 P95</th>{wiki_column}</tr></thead><tbody>{rows}</tbody></table>
            <p>变体补中的题：{gained}。变体丢失的题：{lost}。</p>
            <details><summary>两组均未命中的题</summary><ul>{misses or '<li>无</li>'}</ul></details></section>'''

    def _render_detailed_results(
            self,
            report_data: dict[str, Any],
    ) -> str:
        """渲染详细结果。"""

        configs = report_data["configs"]

        tabs_html = ""
        contents_html = ""

        for i, config in enumerate(configs):
            active_class = "active" if i == 0 else ""

            tabs_html += f"""
            <button class="tab {active_class}" data-tab="config-{i}">
                {config['name']}
                <span class="badge badge-success">{config['summary']['success']}</span>
                <span class="badge badge-danger">{config['summary']['failure']}</span>
            </button>
            """

            results_html = ""

            results = config['results'] if 'wiki_comparison' in report_data else config['results'][:50]
            for result in results:
                status = result.get("status", "unknown")

                if status == "success":
                    badge_class = "badge-success"
                    badge_text = "成功"
                elif status == "timeout":
                    badge_class = "badge-warning"
                    badge_text = "超时"
                else:
                    badge_class = "badge-danger"
                    badge_text = "失败"

                metrics = result.get("metrics") or result.get("completed_metrics", {})
                metrics_html = ""
                if comparison := result.get('wiki_comparison'):
                    hit = '命中' if comparison['evidence_hit'] else '未命中'
                    wiki_note = (f" · Wiki 合并 {comparison['merged_wiki_hits']} 条"
                                 if report_data.get('experiment_design') == 'wiki_ablation' else '')
                    metrics_html = f"<p>参考证据 {hit} · 首字 {comparison['ttft_ms'] / 1000:.2f} 秒{wiki_note}</p>"

                if metrics:
                    if status != 'success':
                        metrics_html = '<p>已完成评分；其余指标待补算。</p>'
                    for key, label in [
                        ("context_precision", "检索精度"),
                        ("context_recall", "检索召回"),
                        ("faithfulness", "忠实度"),
                        ("answer_relevancy", "答案相关性"),
                        ("answer_similarity", "答案相似度"),
                    ]:
                        if key not in metrics:
                            continue
                        value = metrics[key]
                        metrics_html += f"""
                        <div class="test-metric">
                            <div class="test-metric-label">{label}</div>
                            <div class="test-metric-value">{value:.3f}</div>
                        </div>
                        """

                answer_html = ""

                if result.get("answer"):
                    answer_html = f"""
                    <div class="answer-box">
                        <div class="answer-label">生成答案：</div>
                        {result['answer']}
                    </div>
                    """

                error_html = ""

                if result.get("error"):
                    error_html = f"""
                    <div class="answer-box" style="background: #f8d7da;">
                        <div class="answer-label" style="color: #721c24;">错误信息：</div>
                        {result['error']}
                    </div>
                    """

                context_html = ''
                if 'contexts' in result:
                    contexts = result['contexts']
                    delivery = result.get('context_delivery') or {}
                    detail = ''.join(f'<p>引用 {n}</p><pre style="white-space:pre-wrap;overflow-wrap:anywhere">{text}</pre>'
                                     for n, text in enumerate(contexts, 1)) or '<p>未发送参考片段。</p>'
                    context_html = ('<details class="answer-box"><summary>实际送入生成与评分的参考片段 · '
                        + str(len(contexts)) + ' 条</summary>' + detail
                        + '<pre style="white-space:pre-wrap;overflow-wrap:anywhere">'
                        + json.dumps(delivery, ensure_ascii=False, indent=2) + '</pre></details>')

                results_html += f"""
                <div class="test-result">
                    <div class="test-result-header">
                        <div class="test-query">{result.get('case_id') or ''} {result.get('query', 'N/A')}</div>
                        <span class="badge {badge_class}">{badge_text}</span>
                    </div>
                    <div class="test-metrics">
                        {metrics_html}
                    </div>
                    {answer_html}
                    {context_html}
                    {error_html}
                </div>
                """

            contents_html += f"""
            <div id="config-{i}" class="tab-content {active_class}">
                <div style="margin-bottom: 20px;">
                    <strong>配置详情：</strong>
                    Search Mode: {config['config']['search']['search_mode']}, 
                    Top-K: {config['config']['search']['top_k']}, 
                    Chunk Size: {config['config']['search']['chunk_size']},
                    Chunk Overlap: {config['config']['search']['chunk_overlap']},
                    Reranker: {'启用' if config['config']['search']['enable_reranker'] else '禁用'},
                    Reranker Top-K: {config['config']['search']['reranker_top_k']},
                    Context Mode: {config['config']['search'].get('context_mode', 'raw')},
                    Reference Window: {config['config']['search'].get('reference_window', 'query')},
                    Min Relevance: {config['config']['search'].get('rerank_min_score')},
                    Relative Relevance: {config['config']['search'].get('rerank_keep_ratio', 0)},
                    Reflection: {'启用' if config['config']['reflection']['enable_reflection'] else '禁用'}
                </div>
                {results_html}
            </div>
            """

        return f"""
        <div class="section">
            <h2 class="section-title">📝 详细结果</h2>
            <div class="config-tabs">
                {tabs_html}
            </div>
            {contents_html}
        </div>
        """
