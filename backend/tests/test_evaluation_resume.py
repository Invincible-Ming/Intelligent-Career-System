"""Completed optional metrics must remain valid when a paid run resumes."""
import json

import pytest

from app.evaluation.metrics import OPTIONAL_METRIC_NAMES, RAGAS_METRIC_NAMES


class Progress:
    def __init__(self, scores):
        self.scores = scores

    def get(self, key):
        return self.scores if key == "metrics" else None

    def save(self, key, value):
        self.scores = value


@pytest.mark.asyncio
async def test_completed_official_and_optional_scores_resume_without_model_calls(monkeypatch):
    from app.evaluation import ragas_adapter

    async def unexpected(*args, **kwargs):
        raise AssertionError("已完成评分不应再次调用模型或 Embedding")

    monkeypatch.setattr(ragas_adapter.BailianRagasLLM, "agenerate_text", unexpected)
    monkeypatch.setattr(ragas_adapter, "_reference_context_coverage", unexpected)
    scores = {name: .8 for name in (*RAGAS_METRIC_NAMES, *OPTIONAL_METRIC_NAMES)}
    result = await ragas_adapter.evaluate_sample(query="问题", answer="回答", contexts=["正文"],
        reference="参考", reference_contexts=["参考正文"], progress=Progress(scores))
    assert result == scores


@pytest.mark.asyncio
async def test_unknown_checkpoint_metric_still_rejected():
    from app.evaluation.ragas_adapter import evaluate_sample

    with pytest.raises(ValueError, match="未知指标"):
        await evaluate_sample(query="问题", answer="回答", contexts=["正文"], reference="参考",
                              progress=Progress({"invented_accuracy": 1}))


@pytest.mark.asyncio
async def test_ragas_repair_accepts_raw_json_and_keeps_verdict_validation(monkeypatch):
    from app.evaluation import ragas_adapter

    verdict = {"statements": [{"statement": "SLI 是实测指标", "reason": "正文支持", "verdict": 1}]}
    outputs = iter(["{", "```json\n" + json.dumps(verdict, ensure_ascii=False) + "\n```"])

    async def chat(*args, **kwargs):
        return next(outputs)

    monkeypatch.setattr(ragas_adapter.evaluation_llm, "chat", chat)
    llm = ragas_adapter.BailianRagasLLM()
    from ragas.metrics._faithfulness import NLIStatementInput, NLIStatementPrompt

    result = await NLIStatementPrompt().generate(llm=llm,
        data=NLIStatementInput(context="SLI 是实测指标", statements=["SLI 是实测指标"]))
    assert result.model_dump() == verdict
    assert llm.calls == 2
