"""Ablation API configurations may change only the retrieval component switches."""

import copy

import pytest
from pydantic import ValidationError

from app.evaluation.config import ExperimentConfig
from app.services.chat_prefetch import chat_retrieval_profile


def experiment():
    common = {
        **chat_retrieval_profile(),
        "candidate_k": 20,
        "fusion_k": 20,
        "overlap_filter": True,
        "top_k": 4,
        "reranker_top_k": 4,
        "rerank_min_score": None,
        "rerank_keep_ratio": 0,
    }
    groups = [
        {"name": name, "search": {**common, "search_mode": mode, "enable_reranker": rerank}}
        for name, mode, rerank in [
            ("bm25", "bm25", False),
            ("dense", "dense", False),
            ("hybrid", "hybrid", False),
            ("rerank", "hybrid", True),
        ]
    ]
    return {
        "experiment_name": "ablation",
        "design": "retrieval_ablation",
        "test_dataset_path": "fixture.json",
        "baseline": groups[0],
        "variants": groups[1:],
    }


def test_aligned_four_group_configuration_is_accepted():
    result = ExperimentConfig.model_validate(experiment())
    assert result.design == "retrieval_ablation"
    assert all(group.search.context_mode == "chat" for group in [result.baseline, *result.variants])


def test_full_cli_uses_the_same_aligned_design_without_running_models():
    from app.evaluation.cli import create_full_experiment

    result = create_full_experiment()
    assert result.design == "retrieval_ablation"
    groups = [result.baseline, *result.variants]
    assert len(groups) == 4
    assert all(group.search.reference_window == "query" for group in groups)
    assert all(group.search.rerank_min_score is None and group.search.rerank_keep_ratio == 0 for group in groups)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("candidate_k", 40),
        ("top_k", 3),
        ("context_mode", "raw"),
        ("reference_window", "prefix"),
        ("overlap_filter", False),
        ("rerank_keep_ratio", 0.15),
        ("rerank_min_score", 0.01),
    ],
)
def test_one_group_cannot_silently_use_another_policy(field, value):
    payload = copy.deepcopy(experiment())
    # Change the reranked variant so a forbidden BM25 score filter is not the
    # reason the cross-group alignment validator rejects it.
    payload["variants"][-1]["search"][field] = value
    with pytest.raises(ValidationError):
        ExperimentConfig.model_validate(payload)


def test_missing_component_and_different_reflection_are_rejected():
    payload = experiment()
    payload["variants"].pop()
    with pytest.raises(ValidationError, match="四组"):
        ExperimentConfig.model_validate(payload)
    payload = experiment()
    payload["variants"][-1]["reflection"] = {"enable_reflection": True}
    with pytest.raises(ValidationError, match="其他参数必须一致"):
        ExperimentConfig.model_validate(payload)


def test_rerank_ablation_only_changes_the_reranker_switch():
    payload = experiment()
    payload["design"] = "rerank_ablation"
    payload["baseline"], rerank = payload["variants"][-2:]
    payload["variants"] = [rerank]
    result = ExperimentConfig.model_validate(payload)
    assert not result.baseline.search.enable_reranker
    assert result.variants[0].search.enable_reranker

    rerank["search"]["fusion_k"] = 12
    with pytest.raises(ValidationError, match="其他参数必须一致"):
        ExperimentConfig.model_validate(payload)
