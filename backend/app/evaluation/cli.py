#!/usr/bin/env python
"""
RAG 评测命令行工具。

用法：
    # 快速评测（使用默认配置）
    python -m app.evaluation.cli quick --owner-id <用户UUID>

    # 完整评测（多配置对比）
    python -m app.evaluation.cli full --owner-id <用户UUID>

    # 自定义评测
    python -m app.evaluation.cli custom --config config.json --owner-id <用户UUID>
"""

import argparse
import asyncio
import sys
import uuid

from app.core.database import close_database
from app.evaluation.config import (
    EvaluationConfig,
    ExperimentConfig,
    ReflectionConfig,
    SearchConfig,
)
from app.evaluation.llm import evaluation_llm
from app.evaluation.metrics import ragas_metrics
from app.evaluation.runner import EvaluationRunner
from app.services.bailian import bailian_service
from app.services.bm25_service import bm25_service
from app.services.local_models import close_local_models
from app.services.milvus_service import milvus_service
from app.services.redis_pool import close_pool


def create_quick_experiment() -> ExperimentConfig:
    """创建快速评测实验配置（仅 baseline）。"""

    baseline = EvaluationConfig(
        name="baseline",
        search=SearchConfig(
            top_k=5,
            search_mode="hybrid",
            chunk_size=800,
            chunk_overlap=100,
            enable_reranker=True,
        ),
        reflection=ReflectionConfig(
            enable_reflection=False,
        ),
    )

    return ExperimentConfig(
        experiment_name="quick_test",
        baseline=baseline,
        variants=[],
        test_dataset_path="app/evaluation/test_dataset_30.json",
        max_concurrency=5,
        timeout_seconds=120,
    )


def create_full_experiment() -> ExperimentConfig:
    """创建完整评测实验配置（多配置对比）。"""

    baseline = EvaluationConfig(
        name="baseline",
        search=SearchConfig(
            top_k=5,
            search_mode="hybrid",
            chunk_size=800,
            chunk_overlap=100,
            enable_reranker=True,
        ),
        reflection=ReflectionConfig(
            enable_reflection=False,
        ),
    )

    variants = [
        # Top-K 对比
        EvaluationConfig(
            name="top_k_10",
            search=SearchConfig(
                top_k=10,
                reranker_top_k=10,
                search_mode="hybrid",
                chunk_size=800,
                chunk_overlap=100,
                enable_reranker=True,
            ),
            reflection=ReflectionConfig(
                enable_reflection=False,
            ),
        ),
        # 检索模式对比
        EvaluationConfig(
            name="dense_only",
            search=SearchConfig(
                top_k=5,
                search_mode="dense",
                chunk_size=800,
                chunk_overlap=100,
                enable_reranker=False,
            ),
            reflection=ReflectionConfig(
                enable_reflection=False,
            ),
        ),
        EvaluationConfig(
            name="bm25_only",
            search=SearchConfig(
                top_k=5,
                search_mode="bm25",
                chunk_size=800,
                chunk_overlap=100,
                enable_reranker=False,
            ),
            reflection=ReflectionConfig(
                enable_reflection=False,
            ),
        ),
        EvaluationConfig(
            name="without_reranker",
            search=SearchConfig(enable_reranker=False),
        ),
        # Reflection 对比
        EvaluationConfig(
            name="with_reflection",
            search=SearchConfig(
                top_k=5,
                search_mode="hybrid",
                chunk_size=800,
                chunk_overlap=100,
                enable_reranker=True,
            ),
            reflection=ReflectionConfig(
                enable_reflection=True,
                max_iterations=2,
            ),
        ),
    ]

    return ExperimentConfig(
        experiment_name="full_ab_test",
        baseline=baseline,
        variants=variants,
        test_dataset_path="app/evaluation/test_dataset_30.json",
        max_concurrency=5,
        timeout_seconds=120,
    )


async def run_evaluation(
        experiment_config: ExperimentConfig,
        *,
        owner_id: str,
) -> None:
    """运行评测。"""

    print(f"\n{'=' * 80}")
    print(f"🚀 开始评测：{experiment_config.experiment_name}")
    print(f"{'=' * 80}\n")

    runner = EvaluationRunner(experiment_config, owner_id=owner_id)

    try:
        ragas_metrics.ensure_available()
        # CLI runs in its own process, outside FastAPI's startup lifecycle.
        # Populate only this owner's BM25 corpus before evaluating it.
        await milvus_service.initialize()
        rows = await milvus_service.list_chunks(owner_id=runner.owner_id)
        await bm25_service.rebuild(rows)
        report_data = await runner.run()

        # 生成 HTML 报告
        report_path = await runner.generate_html_report()

        print(f"\n{'=' * 80}")
        print("✅ 评测完成！")
        print(f"📊 HTML 报告：{report_path}")
        print(f"{'=' * 80}\n")

        # 打印结果摘要
        print("📈 评测结果摘要：\n")

        for config in report_data["configs"]:
            print(f"【{config['name']}】")
            print(f"  ✓ 成功：{config['summary']['success']} / {config['summary']['total']}")
            print(f"  ✗ 失败：{config['summary']['failure']}")
            print(f"  ⏱ 耗时：{config['summary']['duration']:.2f} 秒")
            for metric_key, label in (
                    ("context_precision", "检索精度"), ("context_recall", "检索召回"),
                    ("faithfulness", "忠实度"), ("answer_relevancy", "答案相关性"),
                    ("answer_similarity", "答案相似度"),
                    ("reference_context_coverage", "参考片段覆盖率")):
                stats = (config.get("metric_stats") or {}).get(metric_key) or {}
                if metric_key == "reference_context_coverage" and not stats.get("n"):
                    continue   # 没有标注参考片段的样本时不显示，避免误读为 0 分
                print(f"  📊 {label}：{config['metrics'].get(metric_key, 0):.3f}"
                      f"（n={stats.get('n', 0)}/{stats.get('total', 0)}）")
            print()

    except Exception as exc:
        print(f"\n❌ 评测失败：{exc}")
        import traceback

        traceback.print_exc()
        sys.exit(1)
    finally:
        await evaluation_llm.close()
        await close_local_models()
        await bailian_service.close()
        await milvus_service.close()
        await close_pool()
        await close_database()


def main():
    """命令行入口。"""

    parser = argparse.ArgumentParser(
        description="RAG 评测命令行工具"
    )

    subparsers = parser.add_subparsers(
        dest="command",
        help="子命令",
    )

    # quick 命令
    quick_parser = subparsers.add_parser(
        "quick",
        help="快速评测（仅 baseline）",
    )

    # full 命令
    full_parser = subparsers.add_parser(
        "full",
        help="完整评测（多配置对比）",
    )

    # custom 命令
    custom_parser = subparsers.add_parser(
        "custom",
        help="自定义评测",
    )
    custom_parser.add_argument(
        "--config",
        type=str,
        required=True,
        help="实验配置 JSON 文件路径",
    )

    for command_parser in (quick_parser, full_parser, custom_parser):
        command_parser.add_argument(
            "--owner-id", type=uuid.UUID, required=True,
            help="只评测此用户 UUID 名下的就绪文档；不支持全用户检索",
        )

    args = parser.parse_args()

    if args.command == "quick":
        experiment = create_quick_experiment()
    elif args.command == "full":
        experiment = create_full_experiment()
    elif args.command == "custom":
        import json
        from pathlib import Path

        config_path = Path(args.config)

        if not config_path.exists():
            print(f"❌ 配置文件不存在：{args.config}")
            sys.exit(1)

        with open(config_path, encoding="utf-8") as f:
            config_data = json.load(f)

        experiment = ExperimentConfig.model_validate(
            config_data
        )
    else:
        parser.print_help()
        sys.exit(1)

    asyncio.run(run_evaluation(experiment, owner_id=str(args.owner_id)))


if __name__ == "__main__":
    main()
