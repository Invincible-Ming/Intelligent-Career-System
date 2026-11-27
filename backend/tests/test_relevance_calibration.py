"""Cutoff development checks protect positive evidence and keep holdout separate."""

from scripts.calibrate_chat_relevance import metrics, recommend


def case(split, positive=0.8, negative=0.02):
    return {
        "split": split,
        "candidates": [
            {"id": 1, "content": "支持回答的正文", "score": positive, "relevant": True},
            {"id": 2, "content": "无关正文", "score": negative, "relevant": False},
        ],
    }


def test_calibration_preserves_baseline_when_no_evidence_justifies_a_change():
    report = recommend([case("calibration", negative=0.001), case("holdout", negative=0.001)], (0.01, 0.15))
    assert (report["recommendation"]["min_score"], report["recommendation"]["keep_ratio"]) == (0.01, 0.15)
    assert report["recommendation"]["holdout_non_regression"]


def test_a_stricter_train_choice_cannot_hide_lost_holdout_evidence():
    # Training favors dropping the .2 negative; heldout positive is only .001.
    report = recommend([case("calibration", negative=0.2), case("holdout", positive=0.001, negative=0.2)], (0.001, 0))
    assert report["recommendation"]["calibration"]["missed_positive"] == 0
    assert not report["recommendation"]["holdout_non_regression"]
    assert report["baseline"]["holdout"]["kept_positive"] == 1


def test_missing_positive_can_abstain_and_scores_are_not_treated_as_probabilities():
    negative_only = {"candidates": [{"id": 1, "content": "弱相关", "score": 0.0099, "relevant": False}]}
    score = metrics([negative_only], 0.01, 0.15)
    assert score["empty_queries"] == 1 and score["kept_negative"] == 0
