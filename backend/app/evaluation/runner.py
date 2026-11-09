"""
评测运行器，支持并发控制、超时处理、进度追踪。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import statistics
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from app.core.config import settings
from app.core.limits import BudgetExceeded
from app.core.prompts import PROMPT_VERSIONS
from app.evaluation.checkpoint import EvaluationCheckpoint
from app.evaluation.config import EvaluationConfig, ExperimentConfig
from app.evaluation.dataset import TestCase, TestDataset
from app.evaluation.executor import rag_executor
from app.evaluation.llm import evaluation_llm
from app.evaluation.metrics import OPTIONAL_METRIC_NAMES, RAGAS_METRIC_NAMES, RAGAS_VERSION, ragas_metrics
from app.evaluation.report import ReportGenerator
from app.evaluation.scope import EvaluationScope, normalize_owner_id, prepare_evaluation_scope

logger = logging.getLogger(__name__)


class EvaluationResult(dict):
    """单个测试用例的评测结果。"""

    pass


class ConfigResult:
    """单个配置的评测结果。"""

    def __init__(
            self,
            config: EvaluationConfig,
    ):
        self.config = config
        self.results: list[EvaluationResult] = []
        self.start_time: float | None = None
        self.end_time: float | None = None
        self.success_count: int = 0
        self.failure_count: int = 0

    @property
    def total_count(self) -> int:
        """总测试数。"""
        return len(self.results)

    @property
    def duration(self) -> float:
        """总耗时（秒）。"""
        if self.start_time and self.end_time:
            return self.end_time - self.start_time
        return 0.0

    @property
    def avg_metrics(self) -> dict[str, float]:
        """成功样本上的各指标均值；失败样本不计入，单独由 metric_stats 说明覆盖率。"""
        return {name: item["mean"] for name, item in self.metric_stats.items()}

    @property
    def metric_stats(self) -> dict[str, dict]:
        """逐指标的均值、中位数、P10/P90、样本数与"失败按 0 计"的保守均值。

        只统计成功样本会系统性高估（超时往往发生在难样本上），
        因此同时给出 n、success_rate 与 conservative_mean，报告里两者并列。
        """
        if not self.results:
            return {}
        total = len(self.results)
        stats: dict[str, dict] = {}
        for name in (*RAGAS_METRIC_NAMES, *OPTIONAL_METRIC_NAMES):
            values = sorted(
                float(result["metrics"][name])
                for result in self.results
                if result.get("status") == "success" and name in (result.get("metrics") or {})
            )
            successes = len(values)
            stats[name] = {
                "mean": sum(values) / successes if successes else 0.0,
                "median": statistics.median(values) if values else 0.0,
                "p10": _percentile(values, 10),
                "p90": _percentile(values, 90),
                "n": successes,
                "total": total,
                "success_rate": successes / total if total else 0.0,
                "conservative_mean": sum(values) / total if total else 0.0,
            }
        return stats


def _percentile(values: list[float], rank: int) -> float:
    """最近秩法分位数，样本量为 0 时返回 0。"""
    if not values:
        return 0.0
    index = max(0, min(len(values) - 1, math.ceil(rank / 100 * len(values)) - 1))
    return values[index]


class EvaluationRunner:
    """评测运行器。"""

    def __init__(
            self,
            experiment_config: ExperimentConfig,
            *,
            owner_id: str,
            scope: EvaluationScope | None = None,
            checkpoint: EvaluationCheckpoint | None = None,
    ):
        self.experiment_config = experiment_config
        self.owner_id = normalize_owner_id(owner_id)
        if scope is not None and scope.owner_id != self.owner_id:
            raise ValueError("评测文档范围与当前用户不一致")
        self.scope = scope
        self.checkpoint = checkpoint
        self.test_dataset: TestDataset | None = None
        self.config_results: dict[str, ConfigResult] = {}
        self.experiment_id = str(uuid.uuid4())[:8]

    async def run(self) -> dict[str, Any]:
        """
        运行完整的 A/B 实验。
        
        返回实验报告数据。
        """

        logger.info(
            "开始评测实验：%s",
            self.experiment_config.experiment_name,
        )
        evaluation_llm.validate_configuration()
        ragas_metrics.ensure_available()

        # All variants use the same owner-bound ready-document snapshot.
        if self.scope is None:
            self.scope = await prepare_evaluation_scope(
                owner_id=self.owner_id, config=self.experiment_config,
            )

        # 加载测试数据集
        self.test_dataset = self._load_dataset(
            self.experiment_config.test_dataset_path
        )

        logger.info(
            "加载测试数据集：%d 条样本",
            self.test_dataset.size,
        )

        # 评测所有配置
        all_configs = [
            self.experiment_config.baseline,
            *self.experiment_config.variants,
        ]

        for config in all_configs:
            logger.info(
                "开始评测配置：%s",
                config.name,
            )

            config_result = await self._evaluate_config(config)
            self.config_results[config.name] = config_result

            logger.info(
                "配置 %s 评测完成：%d 成功，%d 失败，耗时 %.2f 秒",
                config.name,
                config_result.success_count,
                config_result.failure_count,
                config_result.duration,
            )

        # 生成报告
        report_data = self._build_report_data()

        logger.info(
            "评测实验完成：%s",
            self.experiment_config.experiment_name,
        )

        return report_data

    async def _evaluate_config(
            self,
            config: EvaluationConfig,
    ) -> ConfigResult:
        """评测单个配置。"""

        config_result = ConfigResult(config)
        config_result.start_time = time.time()

        # 并发控制
        semaphore = asyncio.Semaphore(
            self.experiment_config.max_concurrency
        )

        tasks = [
            self._evaluate_test_case(
                test_case=test_case,
                config=config,
                semaphore=semaphore,
            )
            for test_case in self.test_dataset.test_cases
        ]

        results = await asyncio.gather(
            *tasks,
            return_exceptions=True,
        )

        for result in results:
            if isinstance(result, BudgetExceeded):
                raise result
            if isinstance(result, Exception):
                config_result.results.append(
                    {
                        "status": "error",
                        "error": str(result),
                    }
                )
                config_result.failure_count += 1
            elif result.get("status") == "success":
                config_result.results.append(result)
                config_result.success_count += 1
            else:
                config_result.results.append(result)
                config_result.failure_count += 1

        config_result.end_time = time.time()

        return config_result

    async def _evaluate_test_case(
            self,
            *,
            test_case: TestCase,
            config: EvaluationConfig,
            semaphore: asyncio.Semaphore,
    ) -> EvaluationResult:
        """评测单个测试用例。"""

        async with semaphore:
            label = hashlib.sha256(test_case.query.encode()).hexdigest()[:8]
            logger.info("开始样本 %s，配置 %s", label, config.name)
            deadline = time.monotonic() + self.experiment_config.timeout_seconds
            progress = self.checkpoint.case(config.model_dump(), test_case.model_dump()) if self.checkpoint else None
            rag_result = progress.get("rag_result") if progress is not None else None
            try:
                # 执行 RAG 查询（带超时）
                if rag_result is None:
                    rag_result = await asyncio.wait_for(
                        rag_executor.execute(
                            query=test_case.query,
                            config=config,
                            owner_id=self.owner_id,
                            allowed_document_ids=list(self.scope.document_ids),
                            document_type=test_case.document_type,
                            progress=progress,
                        ),
                        timeout=self.experiment_config.timeout_seconds,
                    )
                    if progress is not None:
                        progress.save("rag_result", rag_result)
                else:
                    logger.info("样本 %s 复用已完成的回答", label)

                # 计算 RAGAS 指标
                metrics = await asyncio.wait_for(ragas_metrics.evaluate(
                    query=test_case.query,
                    answer=rag_result["answer"],
                    contexts=rag_result["contexts"],
                    ground_truth=test_case.ground_truth,
                    reference_contexts=test_case.reference_contexts,
                    progress=progress,
                ), timeout=max(.001, deadline - time.monotonic()))

                logger.info("样本 %s 评测完成", label)
                return EvaluationResult(
                    {
                        "status": "success",
                        "query": test_case.query,
                        "ground_truth": test_case.ground_truth,
                        "answer": rag_result["answer"],
                        "contexts": rag_result["contexts"],
                        "retrieved_count": rag_result["retrieved_count"],
                        "reflection_iterations": rag_result[
                            "reflection_iterations"
                        ],
                        "metrics": metrics,
                    }
                )

            except BudgetExceeded:
                raise
            except TimeoutError:
                logger.warning("样本 %s 超过总耗时上限 %s 秒", label, self.experiment_config.timeout_seconds)
                return EvaluationResult(
                    {
                        "status": "timeout",
                        "query": test_case.query,
                        "error": f"查询超时（{self.experiment_config.timeout_seconds}秒）",
                        "completed_metrics": (progress.get("metrics") or {}) if progress is not None else {},
                    }
                )

            except Exception as exc:
                logger.error(
                    "评测测试用例失败：%s",
                    test_case.query,
                    exc_info=True,
                )

                return EvaluationResult(
                    {
                        "status": "error",
                        "query": test_case.query,
                        "error": str(exc),
                    }
                )

    def _load_dataset(
            self,
            path: str,
    ) -> TestDataset:
        """加载测试数据集。"""

        dataset_path = Path(path)

        if not dataset_path.exists():
            raise FileNotFoundError(
                f"测试数据集不存在：{path}"
            )

        with open(dataset_path, encoding="utf-8") as f:
            data = json.load(f)

        return TestDataset.model_validate(data)

    def _build_report_data(self) -> dict[str, Any]:
        """构建报告数据。"""

        return {
            "experiment_id": self.experiment_id,
            "experiment_name": self.experiment_config.experiment_name,
            "timestamp": datetime.now().isoformat(),
            "resume": {"enabled": bool(self.checkpoint and self.checkpoint.resumed),
                       "timing_scope": "current_run_only"},
            "evaluator": {
                "backend": "ragas", "version": RAGAS_VERSION,
                "llm_provider": evaluation_llm.provider,
                "chat_model": evaluation_llm.model,
                "thinking_enabled": False if evaluation_llm.provider == "mimo" else None,
                "request_wall_timeout_seconds": settings.EVALUATION_LLM_REQUEST_TIMEOUT,
                "answer_max_retries": settings.EVALUATION_LLM_MAX_RETRIES,
                "embedding_model": (settings.OLLAMA_EMBEDDING_MODEL if settings.EMBEDDING_PROVIDER == 'ollama'
                                    else settings.BAILIAN_EMBEDDING_MODEL),
                "metric_max_llm_calls_per_case": settings.EVALUATION_METRIC_MAX_CALLS,
                "metric_max_retries_per_request": settings.EVALUATION_METRIC_MAX_RETRIES,
                "answer_relevancy_strictness": 3,
                "answer_prompt_version": PROMPT_VERSIONS["rag_answer"],
                "reflection_prompt_version": PROMPT_VERSIONS["rag_reflection"],
            },
            "retrieval_scope": {
                "owner_id": self.owner_id,
                "document_ids": list(self.scope.document_ids),
                "document_count": len(self.scope.document_ids),
                "index_source": "existing_owner_ready_documents",
            },
            "dataset": {
                "name": self.test_dataset.name,
                "size": self.test_dataset.size,
                "description": self.test_dataset.description,
            },
            "configs": [
                {
                    "name": config_result.config.name,
                    "config": config_result.config.model_dump(),
                    "summary": {
                        "total": config_result.total_count,
                        "success": config_result.success_count,
                        "failure": config_result.failure_count,
                        "duration": round(config_result.duration, 2),
                    },
                    "metrics": config_result.avg_metrics,
                    "metric_stats": config_result.metric_stats,
                    "success_rate": round(
                        config_result.success_count / config_result.total_count, 3
                    ) if config_result.total_count else 0.0,
                    "results": config_result.results,
                }
                for config_result in self.config_results.values()
            ],
        }

    async def generate_html_report(
            self,
            output_path: str | None = None,
    ) -> str:
        """生成 HTML 报告。"""

        if not self.config_results:
            raise RuntimeError("请先运行评测")

        report_data = self._build_report_data()

        if output_path is None:
            output_dir = Path("evaluation_reports")
            output_dir.mkdir(exist_ok=True)

            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            output_path = str(
                output_dir
                / f"report_{self.experiment_config.experiment_name}_{timestamp}.html"
            )

        generator = ReportGenerator()
        html = generator.generate(report_data)

        await asyncio.to_thread(Path(output_path).write_text, html, encoding="utf-8")

        logger.info(
            "HTML 报告已生成：%s",
            output_path,
        )

        return output_path
