"""RAGAS 0.3.9 adapters with an independent LLM and existing embedding model."""

# ruff: noqa: E402 —— 必须先安装兼容垫片再导入 ragas，导入顺序是有意为之。
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time

# Set before importing RAGAS; evaluation telemetry is unnecessary for this app.
os.environ["RAGAS_DO_NOT_TRACK"] = "true"

# ragas 仍需导入 langchain-community 0.4 已移除的模块，先补占位再导入。
from app.evaluation import _ragas_compat

_ragas_compat.install()

from langchain_core.outputs import Generation, LLMResult
from ragas import SingleTurnSample
from ragas.embeddings.base import BaseRagasEmbeddings
from ragas.llms.base import BaseRagasLLM
from ragas.metrics import (
    AnswerSimilarity,
    Faithfulness,
    LLMContextPrecisionWithReference,
    LLMContextRecall,
    ResponseRelevancy,
)
from ragas.metrics._answer_relevance import ResponseRelevanceInput
from ragas.prompt.pydantic_prompt import FixOutputFormat
from ragas.run_config import RunConfig

from app.core.config import settings
from app.evaluation.llm import evaluation_llm, transient_model_failure
from app.evaluation.metrics import OPTIONAL_METRIC_NAMES, RAGAS_METRIC_NAMES
from app.services.bailian import ModelServiceError, bailian_service

logger = logging.getLogger(__name__)


class MetricCallLimit(RuntimeError):
    """A failed sample, not a fabricated score or an experiment-wide cancellation."""


def _normalize_format_repair(text: str) -> str:
    """Accept repaired JSON directly while leaving schema validation to RAGAS."""
    candidate = text.strip()
    if candidate.startswith("```") and candidate.endswith("```"):
        candidate = candidate.partition("\n")[2][:-3]
    try:
        payload = json.loads(candidate)
    except ValueError:
        return text
    if isinstance(payload, dict) and "text" in payload:
        if set(payload) != {"text"} or not isinstance(payload["text"], (dict, list)):
            return text
        payload = payload["text"]
    if isinstance(payload, (dict, list)):
        return json.dumps({"text": json.dumps(payload, ensure_ascii=False)}, ensure_ascii=False)
    return text


class BailianRagasLLM(BaseRagasLLM):
    def __init__(self):
        super().__init__(run_config=RunConfig(max_retries=1))
        self.calls = 0

    def generate_text(self, *args, **kwargs):
        raise RuntimeError("评测仅支持异步模型调用")

    async def agenerate_text(self, prompt, n=1, temperature=0.01, stop=None, callbacks=None):
        generations = []
        prompt_text = prompt.to_string()
        format_repair = prompt_text.startswith(FixOutputFormat.instruction + "\n")
        # n>1 时按 RAGAS 的温度策略升温；否则 strictness=3 生成的多个问题几乎相同。
        temperature = self.get_temperature(n) if n > 1 else (0.01 if temperature is None else temperature)
        for _ in range(n):
            for attempt in range(settings.EVALUATION_METRIC_MAX_RETRIES + 1):
                if self.calls >= settings.EVALUATION_METRIC_MAX_CALLS:
                    raise MetricCallLimit("当前样本已达到 RAGAS 模型调用上限（含重试）")
                self.calls += 1
                logger.info("评判请求 %d/%d%s", self.calls, settings.EVALUATION_METRIC_MAX_CALLS,
                            "（重试）" if attempt else "")
                try:
                    text = await evaluation_llm.chat(
                        [{"role": "user", "content": prompt_text}],
                        temperature=temperature,
                        max_output_tokens=settings.EVALUATION_METRIC_MAX_OUTPUT_TOKENS,
                        max_retries=0,
                    )
                    break
                except ModelServiceError as exc:
                    if not transient_model_failure(exc) or attempt >= settings.EVALUATION_METRIC_MAX_RETRIES:
                        raise
                    if self.calls >= settings.EVALUATION_METRIC_MAX_CALLS:
                        raise MetricCallLimit("当前样本已达到 RAGAS 模型调用上限（含重试）") from exc
                    delay = 2 ** attempt
                    logger.warning("评判请求发生临时网络或上游故障，%s 秒后重试（本次调用已计入预算）", delay)
                    await asyncio.sleep(delay)
            generations.append(Generation(text=_normalize_format_repair(text) if format_repair else text))
        return LLMResult(generations=[generations])

    # RAGAS must not layer an additional transport retry over the provider adapter.
    async def generate(self, prompt, n=1, temperature=0.01, stop=None, callbacks=None):
        return await self.agenerate_text(prompt, n, temperature, stop, callbacks)

    def is_finished(self, response):
        return bool(response.generations and response.generations[0])


class PreparedEmbeddings(BaseRagasEmbeddings):
    """RAGAS 0.3.9 relevancy calculates cosine similarity synchronously.

    Vectors are prefetched asynchronously; synchronous scoring only reads memory.
    """

    def __init__(self, vectors):
        super().__init__()
        self.vectors = vectors
        self.dimension = settings.EMBEDDING_DIMENSION

    def _vector(self, text):
        # 未预取的文本可能是空白问题，回零向量而不是 KeyError。
        return self.vectors.get(text or " ", [0.0] * self.dimension)

    def embed_query(self, text):
        return self._vector(text)

    def embed_documents(self, texts):
        return [self._vector(text) for text in texts]

    def embed_text(self, text):
        return self._vector(text)

    async def aembed_query(self, text):
        return self._vector(text)

    async def aembed_documents(self, texts):
        return [self._vector(text) for text in texts]

    async def aembed_text(self, text):
        return self._vector(text)


class AsyncResponseRelevancy(ResponseRelevancy):
    async def _ascore(self, row, callbacks):
        # Keep the official question-generation prompt and scoring formula.
        responses = await self.question_generation.generate_multiple(
            data=ResponseRelevanceInput(response=row["response"]),
            llm=self.llm, callbacks=callbacks, n=self.strictness,
        )
        texts = list(dict.fromkeys([row["user_input"], *(item.question for item in responses)]))
        nonempty = [text for text in texts if text.strip()]
        vectors = await bailian_service.embed(nonempty)
        prepared = dict(zip(nonempty, vectors, strict=True))
        if any(not text.strip() for text in texts):
            # The official scorer returns NaN for completely empty generated questions.
            # Supply zero vectors for isolated empty questions without provider requests.
            prepared.update({text: [0.0] * settings.EMBEDDING_DIMENSION
                             for text in texts if not text.strip()})
        self.embeddings = PreparedEmbeddings(prepared)
        return self._calculate_score(responses, row)


class AsyncAnswerSimilarity(AnswerSimilarity):
    """答案与参考答案的语义相似度：只花 embedding，不占评判模型调用预算。"""

    async def _ascore(self, row, callbacks=None):
        texts = list(dict.fromkeys([row.get("response") or " ", row.get("reference") or " "]))
        vectors = await bailian_service.embed(texts)
        self.embeddings = PreparedEmbeddings(dict(zip(texts, vectors, strict=True)))
        return await super()._ascore(row, callbacks)


def _cosine(left: list[float], right: list[float]) -> float:
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    norm = math.sqrt(sum(a * a for a in left)) * math.sqrt(sum(b * b for b in right))
    return dot / norm if norm else 0.0


async def _reference_context_coverage(reference_contexts, contexts) -> float | None:
    """自研指标：每条参考片段与检索片段的最大余弦相似度的均值。

    衡量"标准证据有没有被检索到"，与 context_recall（基于参考答案）互补；
    不消耗评判模型调用，只在样本带 reference_contexts 时计算。
    """
    if not reference_contexts or not contexts:
        return None
    vectors = await bailian_service.embed([*reference_contexts, *contexts])
    refs, retrieved = vectors[:len(reference_contexts)], vectors[len(reference_contexts):]
    covered = [max(_cosine(ref, item) for item in retrieved) for ref in refs]
    return sum(covered) / len(covered)


async def evaluate_sample(*, query: str, answer: str, contexts: list[str], reference: str,
                          reference_contexts: list[str] | None = None, progress=None):
    llm = BailianRagasLLM()
    sample = SingleTurnSample(
        user_input=query, response=answer, retrieved_contexts=contexts, reference=reference,
    )
    metrics = {
        "context_precision": LLMContextPrecisionWithReference(llm=llm),
        "context_recall": LLMContextRecall(llm=llm),
        "faithfulness": Faithfulness(llm=llm),
        "answer_relevancy": AsyncResponseRelevancy(llm=llm, strictness=3),
        "answer_similarity": AsyncAnswerSimilarity(),
    }
    if not contexts:
        # 没有检索结果时，检索类与忠实度不评，避免无意义调用与 NaN。
        metrics = {name: metric for name, metric in metrics.items()
                   if name in ("answer_relevancy", "answer_similarity")}
    # Serial metrics share one attempt counter, including transport retries.
    scores = (progress.get("metrics") or {}) if progress is not None else {}
    if not isinstance(scores, dict) or set(scores) - set((*RAGAS_METRIC_NAMES, *OPTIONAL_METRIC_NAMES)):
        raise ValueError("评测进度包含未知指标")
    if any(not isinstance(value, (float, int)) or not math.isfinite(value) or not 0 <= value <= 1
           for value in scores.values()):
        raise ValueError("评测进度包含无效分数")
    for name, metric in metrics.items():
        if name in scores:
            logger.info("复用已完成指标：%s", name)
            continue
        started = time.monotonic()
        logger.info("开始评判指标：%s", name)
        value = float(await metric.single_turn_ascore(sample))
        if not math.isfinite(value):
            raise ValueError(f"RAGAS 指标 {name} 无有效分数")
        scores[name] = max(0.0, min(1.0, value))
        if progress is not None:
            progress.save("metrics", scores)
        logger.info("指标完成：%s，用时 %.1f 秒", name, time.monotonic() - started)
    coverage = scores.get(OPTIONAL_METRIC_NAMES[0])
    if coverage is None:
        coverage = await _reference_context_coverage(reference_contexts or [], contexts)
    if coverage is not None:
        scores[OPTIONAL_METRIC_NAMES[0]] = max(0.0, min(1.0, coverage))
        if progress is not None:
            progress.save("metrics", scores)
    return scores
