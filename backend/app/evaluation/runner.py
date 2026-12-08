"""
评测运行器，支持并发控制、超时处理、进度追踪。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import os
import statistics
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from app.core.config import settings
from app.core.limits import BudgetExceeded, InvocationBudget, invocation_budget, operation_actor_is_admin
from app.core.prompts import PROMPT_VERSIONS
from app.evaluation.checkpoint import EvaluationCheckpoint
from app.evaluation.config import EvaluationConfig, ExperimentConfig
from app.evaluation.dataset import TestCase, TestDataset
from app.evaluation.executor import rag_executor
from app.evaluation.llm import evaluation_llm
from app.evaluation.metrics import OPTIONAL_METRIC_NAMES, RAGAS_METRIC_NAMES, RAGAS_VERSION, ragas_metrics
from app.evaluation.report import ReportGenerator
from app.evaluation.reproducibility import artifact_drift, build_snapshot, local_model_artifacts, runtime_snapshot
from app.evaluation.scope import (
    EvaluationScope,
    EvaluationSnapshotChanged,
    normalize_owner_id,
    prepare_evaluation_scope,
    validate_scope_access,
)
from app.evaluation.wiki_comparison import (
    BenchmarkError,
    PassageMatch,
    answer,
    comparison_metrics,
    raw_context,
    score_citations,
    wiki_context,
    wiki_digest,
)
from app.services.bailian import bailian_service
from app.services.chat_prefetch import needs_wiki_evidence
from app.services.credits import InsufficientCredits
from app.services.execution_manifest import fingerprint

logger = logging.getLogger(__name__)


def _write_report(path: Path, html: str):
    # A failed retry must leave the previous report intact, even on shutdown.
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         prefix='.evaluation-', suffix='.tmp', delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(html)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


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
            checkpoint_path: Path | None = None,
            resume_checkpoint: bool = False,
            on_progress=None,
    ):
        self.experiment_config = experiment_config
        self.owner_id = normalize_owner_id(owner_id)
        if scope is not None and scope.owner_id != self.owner_id:
            raise ValueError("评测文档范围与当前用户不一致")
        self.scope = scope
        self.checkpoint = checkpoint
        self.checkpoint_path = checkpoint_path
        self.resume_checkpoint = resume_checkpoint
        self.on_progress = on_progress
        self.finished_cases = 0
        self.test_dataset: TestDataset | None = None
        self.config_results: dict[str, ConfigResult] = {}
        self.experiment_id = str(uuid.uuid4())[:8]
        self.reproducibility = None
        self.dataset_sha256 = None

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
        is_wiki = self.experiment_config.design == 'wiki_ablation'
        if self.experiment_config.citation_comparison:
            # Validate the answer provider without issuing a model request.
            _ = bailian_service.chat_client
        else:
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
        if self.experiment_config.case_limit:
            self.test_dataset.test_cases = self.test_dataset.test_cases[:self.experiment_config.case_limit]
        if self.scope.dataset_sha256 and self.scope.dataset_sha256 != self.dataset_sha256:
            raise EvaluationSnapshotChanged('评测题库在准备后已变化，请重新创建实验')
        self.reproducibility = build_snapshot(self.experiment_config, self.test_dataset, self.scope,
            self.dataset_sha256, await local_model_artifacts())
        if is_wiki:
            self.reproducibility['wiki_catalog_sha256'] = await wiki_digest(self.scope)
            self.reproducibility['fingerprint'] = fingerprint({key: value for key, value in self.reproducibility.items()
                if key != 'fingerprint'})
        if self.checkpoint_path is not None:
            # A retry must match the original corpus, selected cases, models,
            # implementation and settings before any paid request is made.
            manifest = {'owner_id': self.owner_id,
                'config': self.experiment_config.model_dump(mode='json'),
                'endpoint_sha256': fingerprint(settings.MIMO_BASE_URL if evaluation_llm.provider == 'mimo'
                    else settings.BAILIAN_BASE_URL),
                'snapshot': self.reproducibility}
            self.checkpoint = EvaluationCheckpoint(self.checkpoint_path, manifest,
                resume=self.checkpoint_path if self.resume_checkpoint else None)

        logger.info(
            "加载测试数据集：%d 条样本",
            self.test_dataset.size,
        )

        # 评测所有配置
        all_configs = [
            self.experiment_config.baseline,
            *self.experiment_config.variants,
        ]

        if self.experiment_config.citation_comparison:
            await self._evaluate_citation_configs(all_configs)
        else:
            for config in all_configs:
                logger.info("开始评测配置：%s", config.name)
                config_result = await self._evaluate_config(config)
                self.config_results[config.name] = config_result
                logger.info("配置 %s 评测完成：%d 成功，%d 失败，耗时 %.2f 秒", config.name,
                            config_result.success_count, config_result.failure_count, config_result.duration)

        # 生成报告
        self._assert_run_snapshot()
        if is_wiki and self.reproducibility['wiki_catalog_sha256'] != await wiki_digest(self.scope):
            raise EvaluationSnapshotChanged('Wiki 在评测期间已更新，请重新创建实验')
        after = await local_model_artifacts()
        if artifact_drift(self.reproducibility['local_artifacts'], after):
            raise EvaluationSnapshotChanged('本地模型清单摘要在评测期间发生变化，请重新创建实验')
        self.reproducibility['final_artifact_check'] = after
        self.reproducibility['fingerprint'] = fingerprint({key: value for key, value in self.reproducibility.items()
            if key != 'fingerprint'})
        report_data = self._build_report_data()

        logger.info(
            "评测实验完成：%s",
            self.experiment_config.experiment_name,
        )

        return report_data

    async def _evaluate_citation_configs(self, configs):
        """Pair the two arms on the same original retrieval, alternating model-call order."""
        source_ids = {row['file_sha256']: row['id'] for row in self.scope.corpus_documents}
        semaphore = asyncio.Semaphore(self.experiment_config.max_concurrency)
        raw_slot = asyncio.Lock()
        progress_slot = asyncio.Lock()
        total = self.test_dataset.size * 2
        started = time.time()

        async def paired(index, case):
            async with semaphore:
                await validate_scope_access(self.scope)
                self._assert_run_snapshot()
                expected = PassageMatch.from_case(case, source_ids)
                results = await self._citation_case(configs, case, expected, raw_slot, reverse=bool(index % 2))
                await validate_scope_access(self.scope)
                async with progress_slot:
                    self.finished_cases += len(results)
                    if self.on_progress:
                        await self.on_progress(self.finished_cases, total)
                return results

        tasks = [asyncio.create_task(paired(index, case)) for index, case in enumerate(self.test_dataset.test_cases)]
        try:
            pairs = await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        for config, rows in zip(configs, zip(*pairs, strict=True), strict=True):
            result = ConfigResult(config)
            result.start_time, result.end_time = started, time.time()
            result.results = list(rows)
            result.success_count = sum(row['status'] == 'success' for row in rows)
            result.failure_count = len(rows) - result.success_count
            self.config_results[config.name] = result

    async def _citation_case(self, configs, case, expected, raw_slot, *, reverse):
        steps = [self.checkpoint.case(config.model_dump(mode='json'), case.model_dump(mode='json'))
                 if self.checkpoint else None for config in configs]
        finished = [step.get('result') if step is not None else None for step in steps]
        answers = [step.get('wiki_answer') if step is not None else None for step in steps]
        todo = [i for i in (range(1, -1, -1) if reverse else range(2)) if finished[i] is None]
        if not todo:
            return finished
        compare_topk = self.experiment_config.design == 'topk_ablation'
        pool_config = configs[1] if compare_topk else configs[0]
        timeout = self.experiment_config.timeout_seconds
        budget = invocation_budget.set(InvocationBudget(time.monotonic() + timeout, max_calls=10,
            model_timeout=settings.EVALUATION_LLM_REQUEST_TIMEOUT))
        errors = {}
        try:
            async with asyncio.timeout(timeout):
                if any(answers[i] is None for i in todo):
                    async with raw_slot:
                        started = time.perf_counter()
                        original = await raw_context(rag_executor, self.scope, pool_config, case)
                        raw_seconds = time.perf_counter() - started
                    for i in todo:
                        if answers[i] is not None:
                            continue
                        try:
                            started = time.perf_counter()
                            include_wiki = i == 1 and not compare_topk and needs_wiki_evidence(
                                case.query, original, limit=configs[i].search.top_k)
                            wiki = []
                            if include_wiki:
                                async with raw_slot:
                                    started = time.perf_counter()
                                    wiki = await wiki_context(self.scope, case.query, original)
                            wiki_seconds = time.perf_counter() - started if include_wiki else 0.0
                            rows = original[:configs[i].search.top_k] if compare_topk else original
                            answers[i] = await answer(case, rows, wiki, raw_seconds, wiki_seconds, expected,
                                stream_limit=None, use_tool_envelope=False, max_references=configs[i].search.top_k)
                            if steps[i] is not None:
                                steps[i].save('wiki_answer', answers[i])
                        except (BudgetExceeded, InsufficientCredits):
                            raise
                        except Exception as exc:
                            errors[i] = self._wiki_error(exc)
                pending = [i for i in todo if answers[i] is not None]
                if pending:
                    order = (1, 0) if reverse else (0, 1)
                    judgments = await score_citations(*(answers[i] if i in pending else None for i in order))
                    for i, decisions in zip(order, judgments, strict=True):
                        if i not in pending:
                            continue
                        item = answers[i]
                        finished[i] = self._wiki_result(case, item, decisions)
                        if steps[i] is not None:
                            steps[i].save('result', finished[i])
        except (BudgetExceeded, InsufficientCredits):
            raise
        except Exception as exc:
            for i in todo:
                if finished[i] is None:
                    errors.setdefault(i, self._wiki_error(exc))
        finally:
            invocation_budget.reset(budget)
        for i, error in errors.items():
            finished[i] = {**self._wiki_result(case, answers[i], None), 'status': 'error', 'error': error}
        return finished

    @staticmethod
    def _wiki_error(exc):
        if isinstance(exc, BenchmarkError):
            return {'output_truncated': '回答达到输出长度上限', 'stream_incomplete': '流式回答未完成',
                'tool_result_budget': '引用超过输出预算', 'judge_citation_ids_mismatch': '裁判返回的引用编号不完整'}.get(
                    exc.code, '引用对照未完成')
        if isinstance(exc, TimeoutError):
            return '本题超时'
        return type(exc).__name__

    @staticmethod
    def _wiki_result(case, item, decisions):
        result = {'status': 'success', 'case_id': case.metadata.get('case_id'), 'query': case.query,
            'ground_truth': case.ground_truth, 'source_article': case.metadata.get('source_article')}
        if item is not None:
            sources = item['sources']
            result.update(answer=item['answer'], retrieved_count=item['reference_count'],
                contexts=[row['excerpt'] for row in sources], context_delivery={'sources': sources},
                wiki_comparison={key: item[key] for key in ('ttft_ms', 'evidence_hit', 'cited_gold_evidence',
                                                            'cited_ids', 'wiki_hits', 'merged_wiki_hits')})
            result['wiki_comparison']['citation_support'] = decisions
            result['wiki_comparison']['wiki_ms'] = item.get('wiki_ms', 0.0)
        return result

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

        async def indexed(index, test_case):
            try:
                return index, await self._bounded_test_case(test_case=test_case, config=config, semaphore=semaphore)
            except (EvaluationSnapshotChanged, BudgetExceeded, InsufficientCredits):
                raise
            except Exception as exc:
                return index, exc
        tasks = [asyncio.create_task(indexed(index, case)) for index, case in enumerate(self.test_dataset.test_cases)]
        results = [None] * len(tasks)
        try:
            for completed in asyncio.as_completed(tasks):
                index, result = await completed
                results[index] = result  # Preserve dataset order despite fail-fast completion.
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        for result in results:
            if isinstance(result, EvaluationSnapshotChanged):
                raise result
            if isinstance(result, (BudgetExceeded, InsufficientCredits)):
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

    async def _bounded_test_case(self, *, test_case, config, semaphore):
        # Queue waiting does not consume the per-case inference deadline.
        async with semaphore:
            budget_token = invocation_budget.set(InvocationBudget(
                time.monotonic() + self.experiment_config.timeout_seconds,
                max_calls=64, model_timeout=settings.EVALUATION_LLM_REQUEST_TIMEOUT,
            ))
            actor_token = operation_actor_is_admin.set(False)
            try:
                await validate_scope_access(self.scope)
                self._assert_run_snapshot()
                result = await self._evaluate_test_case(
                    test_case=test_case, config=config, semaphore=asyncio.Semaphore(1),
                )
                await validate_scope_access(self.scope)
                self._assert_run_snapshot()
                self.finished_cases += 1
                if self.on_progress:
                    await self.on_progress(self.finished_cases, self.test_dataset.size *
                                           (1 + len(self.experiment_config.variants)))
                return result
            finally:
                invocation_budget.reset(budget_token)
                operation_actor_is_admin.reset(actor_token)

    def _assert_run_snapshot(self):
        if self.reproducibility and fingerprint(runtime_snapshot()) != fingerprint(self.reproducibility['runtime']):
            raise EvaluationSnapshotChanged('运行配置在评测期间已变化，请重新创建实验')
        if self.dataset_sha256 and hashlib.sha256(Path(self.experiment_config.test_dataset_path).read_bytes()).hexdigest() != self.dataset_sha256:
            raise EvaluationSnapshotChanged('评测题库在运行期间已变化，请重新创建实验')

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
            # JSON mode normalises typed defaults (e.g. 1 versus 1.0) across a
            # config save/load cycle, so an identical Web retry finds its case.
            progress = self.checkpoint.case(config.model_dump(mode='json'), test_case.model_dump(mode='json')) if self.checkpoint else None
            completed = progress.get('result') if progress is not None else None
            if completed is not None and completed.get('status') == 'success':
                return EvaluationResult(completed)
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
                            public_document_ids=list(self.scope.public_document_ids),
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
                result = EvaluationResult(
                    {
                        "status": "success",
                        "query": test_case.query,
                        "ground_truth": test_case.ground_truth,
                        "answer": rag_result["answer"],
                        "contexts": rag_result["contexts"],
                        "retrieved_count": rag_result["retrieved_count"],
                        "retrieval_stages": rag_result.get('retrieval_stages', []),
                        'context_delivery': rag_result.get('context_delivery'),
                        "reflection_iterations": rag_result[
                            "reflection_iterations"
                        ],
                        "metrics": metrics,
                    }
                )
                if progress is not None:
                    progress.save('result', result)
                return result

            except (BudgetExceeded, InsufficientCredits):
                raise
            except TimeoutError:
                logger.warning("样本 %s 超过总耗时上限 %s 秒", label, self.experiment_config.timeout_seconds)
                return EvaluationResult(
                    {
                        "status": "timeout",
                        "query": test_case.query,
                        "error": f"查询超时（{self.experiment_config.timeout_seconds}秒）",
                        "completed_metrics": (progress.get("metrics") or {}) if progress is not None else {},
                        "answer": (rag_result or {}).get('answer'),
                        "contexts": (rag_result or {}).get('contexts', []),
                        "retrieval_stages": (rag_result or {}).get('retrieval_stages', []),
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
                        "completed_metrics": (progress.get("metrics") or {}) if progress is not None else {},
                        "answer": (rag_result or {}).get('answer'),
                        "contexts": (rag_result or {}).get('contexts', []),
                        "retrieval_stages": (rag_result or {}).get('retrieval_stages', []),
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

        raw = dataset_path.read_bytes()
        self.dataset_sha256 = hashlib.sha256(raw).hexdigest()
        return TestDataset.model_validate_json(raw)

    def _build_report_data(self) -> dict[str, Any]:
        """构建报告数据。"""

        report = {
            "experiment_id": self.experiment_id,
            "experiment_name": self.experiment_config.experiment_name,
            'experiment_design': self.experiment_config.design,
            "timestamp": datetime.now().isoformat(),
            "reproducibility": self.reproducibility,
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
                "reranker_provider": settings.RERANKER_PROVIDER,
                "reranker_model": (settings.QWEN_RERANK_MODEL if settings.RERANKER_PROVIDER == 'qwen'
                                   else settings.RERANKER_MODEL),
                "metric_max_llm_calls_per_case": settings.EVALUATION_METRIC_MAX_CALLS,
                "metric_max_output_tokens": min(settings.EVALUATION_METRIC_MAX_OUTPUT_TOKENS,
                                                settings.MODEL_MAX_OUTPUT_TOKENS),
                "metric_max_retries_per_request": settings.EVALUATION_METRIC_MAX_RETRIES,
                "answer_relevancy_strictness": 3,
                "answer_prompt_version": PROMPT_VERSIONS["rag_answer"],
                "reflection_prompt_version": PROMPT_VERSIONS["rag_reflection"],
            },
            "retrieval_scope": {
                "owner_id": self.owner_id,
                "document_ids": list(self.scope.document_ids),
                "document_count": len(self.scope.document_ids),
                "index_source": "existing_public_ready_documents" if self.scope.public_document_ids
                                else "existing_owner_ready_documents",
                "document_scope": self.experiment_config.document_scope,
            },
            "dataset": {
                "name": self.test_dataset.name,
                "size": self.test_dataset.size,
                "description": self.test_dataset.description,
                "reference_status": self.test_dataset.reference_status,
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
        if self.experiment_config.citation_comparison:
            report['wiki_comparison'] = comparison_metrics(report['configs'])
            report['evaluator'].update(backend='引用支持度裁判', version='', answer_model=settings.chat_model,
                answer_prompt_version='citation-comparison-v1', reflection_prompt_version='未启用')
        return report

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
                / f"report_{self.experiment_id}_{timestamp}.html"
            )

        generator = ReportGenerator()
        html = generator.generate(report_data)

        await asyncio.to_thread(_write_report, Path(output_path), html)

        logger.info(
            "HTML 报告已生成：%s",
            output_path,
        )

        return output_path
