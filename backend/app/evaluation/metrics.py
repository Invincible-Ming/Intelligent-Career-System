"""Official RAGAS metrics, with bounded provider calls and no synthetic fallback scores."""
from __future__ import annotations

import math
from importlib.metadata import PackageNotFoundError, version

RAGAS_VERSION = "0.3.9"

# 四个官方指标 + 一个 embedding 相似度；不再合成总分，各指标独立呈现。
RAGAS_METRIC_NAMES = (
    "context_precision", "context_recall", "faithfulness",
    "answer_relevancy", "answer_similarity",
)
# 自研指标，不属于 RAGAS 官方口径：仅当样本提供了 reference_contexts 时才计算。
OPTIONAL_METRIC_NAMES = ("reference_context_coverage",)


class RAGASMetrics:
    """Adapter for the pinned RAGAS package; importing the app does not require it."""

    def ensure_available(self) -> None:
        try:
            installed = version("ragas")
        except PackageNotFoundError as exc:
            raise ValueError(
                "评测需要安装 RAGAS：在 backend 目录执行 "
                "python -m pip install -r requirements-evaluation.txt"
            ) from exc
        if installed != RAGAS_VERSION:
            raise ValueError(f"评测适配器要求 ragas=={RAGAS_VERSION}，当前版本为 {installed}")
        # Resolve optional dependencies before starting a paid/background experiment.
        try:
            from app.evaluation.ragas_adapter import evaluate_sample  # noqa: F401
        except ImportError as exc:
            raise ValueError("RAGAS 依赖不完整，请重新安装 requirements-evaluation.txt") from exc

    async def evaluate(
        self, *, query: str, answer: str, contexts: list[str],
        ground_truth: str | None = None, reference_contexts: list[str] | None = None,
        progress=None,
    ) -> dict[str, float]:
        self.ensure_available()
        if not ground_truth or not ground_truth.strip():
            raise ValueError("完整 RAGAS 四指标评测需要非空 ground_truth")
        if not answer.strip():
            # 空回答是真实的 0 分，不是基础设施故障。
            return {name: 0.0 for name in RAGAS_METRIC_NAMES}
        from app.evaluation.ragas_adapter import evaluate_sample

        raw = await evaluate_sample(
            query=query, answer=answer, contexts=contexts, reference=ground_truth,
            reference_contexts=reference_contexts, progress=progress,
        )
        metrics = {}
        for name, value in raw.items():
            score = float(value)
            if not math.isfinite(score):
                raise ValueError(f"RAGAS 指标 {name} 无有效分数，当前样本应记为失败")
            metrics[name] = max(0.0, min(1.0, score))
        if not contexts:
            # 没有检索结果时，检索类与忠实度按 0 计；相关性与相似度仍然有效。
            for name in ("context_precision", "context_recall", "faithfulness"):
                metrics.setdefault(name, 0.0)
        missing = set(RAGAS_METRIC_NAMES) - set(metrics)
        if missing:
            raise ValueError(f"RAGAS 指标缺失：{sorted(missing)}")
        return metrics


ragas_metrics = RAGASMetrics()
