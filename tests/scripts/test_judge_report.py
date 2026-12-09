"""Tests for the judge validation report (scripts/judge_report.py) and
Cohen's kappa. No network, no DB."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

import judge_report as jr  # noqa: E402
from _eval_common import cohen_kappa  # noqa: E402
from _labels import index_annotations, load_set, make_annotation  # noqa: E402

A = "https://arxiv.org/abs/2401.00001"
B = "https://arxiv.org/abs/2401.00002"
C = "https://arxiv.org/abs/2401.00003"
M = "claude-opus-5-5"


def j(aid, value, task="relevant", *, run="run1", prompt="p1", rubric="r1", borderline=False):
    return make_annotation(aid, task, value, kind="llm", labeller_id=M, run_id=run, prompt_sha=prompt,
                           rubric_sha=rubric, rationale=f"why {value}", borderline=borderline)


def legacy(aid, value, task="relevant"):
    return make_annotation(aid, task, value, kind="llm", labeller_id="claude-unrecorded", run_id="legacy",
                           legacy=True)


# --- kappa -----------------------------------------------------------------------


def test_kappa_known_values():
    assert cohen_kappa([(True, True), (False, False)]) == pytest.approx(1.0)
    assert cohen_kappa([(True, False), (False, True)]) == pytest.approx(-1.0)
    # Classic 2x2: a=20 b=5 c=10 d=15 -> po=0.7, pe=0.5 -> 0.4
    pairs = [(True, True)] * 20 + [(True, False)] * 5 + [(False, True)] * 10 + [(False, False)] * 15
    assert cohen_kappa(pairs) == pytest.approx(0.4)


def test_kappa_undefined():
    assert cohen_kappa([]) is None
    assert cohen_kappa([(True, True)] * 5) is None


# --- report sections -------------------------------------------------------------


def test_filter_by_version_excludes_legacy_and_other_versions():
    anns = [j(A, True), j(A, True, rubric="r0"), legacy(A, True)]
    assert [jr.is_judge(a, M, "p1", "r1") for a in anns] == [True, False, False]
    assert jr.is_judge(anns[1], M, None, None)


def test_self_agreement_flip_rate_kappa_and_tags():
    tags_a = {"x": True, "y": False}
    tags_b = {"x": True, "y": True}
    anns = [j(A, True), j(A, True), j(A, tags_a, "tags"), j(A, tags_b, "tags"),
            j(B, True), j(B, False), j(B, tags_a, "tags"),
            j(C, False), j(C, False)]
    sa = jr.self_agreement(anns)
    assert sa.n_papers == 3 and sa.flips == [B] and sa.flip_rate == pytest.approx(1 / 3)
    assert sa.n_tag_papers == 1 and sa.tag_phrase_flips == 1 and sa.tag_phrases == 2
    assert sa.tag_papers_differing == [A]


def test_samples_pair_within_a_run_only():
    anns = [j(A, True, run="r1"), j(A, False, run="r2")]
    assert jr.self_agreement(anns).n_papers == 0


def test_compare_with_legacy():
    anns = [legacy(A, True), legacy(A, {"x": True, "y": False}, "tags"), j(A, True), j(A, True),
            j(A, {"x": True, "y": True}, "tags"), j(A, {"x": True, "y": True}, "tags"),
            legacy(B, True), j(B, False), j(B, False),
            legacy(C, False), j(C, True), j(C, False)]
    lc = jr.compare_with_legacy(index_annotations(anns), [A, B, C])
    assert (lc.n_compared, lc.n_agree) == (2, 1)
    assert lc.disagreements == [(B, True, False)]
    assert lc.judge_contested == [C]
    assert (lc.tag_phrases, lc.tag_agree, lc.tag_diffs) == (2, 1, {A: ["y"]})


def test_canary():
    canary = {"aids": [A, B, C], "strata": {A: "clear-safety", B: "clear-unrelated", C: "clear-safety"}}
    anns = [j(A, True), j(A, True), j(B, True), j(B, False)]
    cr = jr.check_canary(index_annotations(anns), canary)
    assert (cr.n, cr.passed, cr.unjudged) == (2, 1, [C])
    assert cr.misses == [(B, "clear-unrelated", "contested (samples disagree)")]


def test_committed_canary_set_is_balanced_and_complete():
    s = load_set("canary")
    assert set(s["strata"]) == set(s["aids"])
    assert set(s["strata"].values()) == set(jr.CANARY_EXPECTED)
    assert 10 <= len(s["aids"]) <= 15
