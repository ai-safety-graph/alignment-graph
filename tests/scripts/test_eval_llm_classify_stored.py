from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from eval_llm_classify import common_value, score_paper, stored_prediction  # noqa: E402


def _row(**kw):
    row = {"llm_relevant": True, "llm_tags": ["interpretability"], "llm_confidence": 0.9,
           "llm_reason": "r", "llm_prompt_sha": "65f1c34e2cf6", "llm_model": "gpt-5.6-luna"}
    row.update(kw)
    return row


def test_stored_prediction_maps_columns():
    assert stored_prediction(_row()) == {
        "relevant": True, "tags": ["interpretability"], "confidence": 0.9, "reason": "r",
        "prompt_sha": "65f1c34e2cf6", "model": "gpt-5.6-luna"}


def test_stored_prediction_null_tags_and_sha():
    pred = stored_prediction(_row(llm_relevant=False, llm_tags=None, llm_prompt_sha=None))
    assert pred["relevant"] is False and pred["tags"] == [] and pred["prompt_sha"] is None


def test_unclassified_paper_has_no_stored_prediction():
    assert stored_prediction(_row(llm_relevant=None)) is None


def test_common_value():
    assert common_value(["a", "a"]) == "a"
    assert common_value(["a", None]) is None
    assert common_value([None, None]) is None
    assert common_value([]) is None


def test_stored_prediction_scores_like_a_live_one():
    pred = stored_prediction(_row())
    r = score_paper(True, {"interpretability": True, "governance": False}, pred["relevant"], set(pred["tags"]))
    assert r.relevance.tp == 1 and r.tags.tp == 1 and r.tags.fp == 0
