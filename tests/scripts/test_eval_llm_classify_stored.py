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


def test_summarize_and_metrics_by_gold_keep_kinds_apart():
    from eval_llm_classify import metrics_by_gold, summarize

    results = {"h": score_paper(True, {}, False, set()),       # human gold: a miss
               "l1": score_paper(True, {}, True, set()),      # LLM gold: a hit
               "l2": score_paper(False, {}, False, set())}
    boot = {"n": 0, "seed": 0}
    tiers = {"human": ["h"], "llm": ["l1", "l2"]}
    by_gold = {k: summarize({pid: results[pid] for pid in v}, boot) for k, v in tiers.items()}
    logged = metrics_by_gold(by_gold, tiers)
    assert logged["human"]["n"] == 1 and logged["human"]["relevance"]["r"] == 0.0
    assert logged["llm"]["n"] == 2 and logged["llm"]["relevance"]["r"] == 1.0
    pooled = summarize(results, boot)["rel"]
    assert (pooled.tp, pooled.fn, pooled.tn) == (1, 1, 1)
