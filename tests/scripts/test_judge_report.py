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


# --- judge vs human ----------------------------------------------------------------


def h(aid, value, task="relevant", who="alice", note=""):
    return make_annotation(aid, task, value, kind="human", labeller_id=who, run_id=f"s-{who}", rationale=note)


def paper(n):
    return f"https://arxiv.org/abs/2402.{n:05d}"


def test_compare_with_humans_known_confusion_and_kappa():
    # 20 agree yes, 5 human yes / judge no, 10 human no / judge yes, 15 agree no:
    # the classic 2x2, kappa 0.4.
    anns, aids = [], []
    cells = [(True, True)] * 20 + [(True, False)] * 5 + [(False, True)] * 10 + [(False, False)] * 15
    for i, (hv, jv) in enumerate(cells):
        a = paper(i)
        aids.append(a)
        anns += [h(a, hv), j(a, jv), j(a, jv)]
    # Left out of the comparison: humans tied, judge split, no judge label.
    tie, split, unjudged = paper(900), paper(901), paper(902)
    anns += [h(tie, True, who="a"), h(tie, False, who="b"), j(tie, True), j(tie, True),
             h(split, True), j(split, True), j(split, False), h(unjudged, False)]
    hc = jr.compare_with_humans(index_annotations(anns), aids + [tie, split, unjudged], "relevant")
    assert hc.n_human == 52
    assert hc.confusion() == {(True, True): 20, (True, False): 5, (False, True): 10, (False, False): 15}
    assert hc.kappa == pytest.approx(0.4)
    assert len(hc.disagreements) == 15
    assert (hc.human_contested, hc.judge_contested, hc.no_judge) == ([tie], [split], [unjudged])


def test_compare_with_humans_tags_only_where_both_say_relevant():
    t1, t2 = {"x": True, "y": False}, {"x": True, "y": True, "z": False}
    anns = [h(A, True), h(A, t1, task="tags"), j(A, True), j(A, True), j(A, t2, task="tags"), j(A, t2, task="tags"),
            h(B, True), h(B, {"x": True}, task="tags"), j(B, False), j(B, False)]
    # C: two of three humans say not relevant; the minority's tags don't count.
    anns += [h(C, False, who="a"), h(C, False, who="b"), h(C, True, who="c"), h(C, {"x": True}, task="tags", who="c"),
             j(C, True), j(C, True), j(C, {"x": False}, task="tags"), j(C, {"x": False}, task="tags")]
    hc = jr.compare_with_humans(index_annotations(anns), [A, B, C], "tags")
    assert hc.n_human == 2  # A and B; C has no human tags to score
    assert sorted(hc.phrase_pairs) == [(False, True), (True, True)]  # shared phrases x, y of A
    assert hc.tag_diffs == {A: ["y"]}
    assert hc.judge_not_relevant == [B]


def section(anns, aids, min_human=30):
    import contextlib
    import io
    idx = index_annotations(anns)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        jr.print_human_section(jr.compare_with_humans(idx, aids, "relevant"), idx, idx, {}, min_human)
    return out.getvalue()


def test_section_turns_on_at_min_human():
    anns, aids = [], []
    for i in range(30):
        a = paper(i)
        aids.append(a)
        anns += [h(a, i % 3 != 0, note=f"human note {i}"), j(a, True), j(a, True)]
    off = section(anns[:-3], aids[:-1])
    assert "29 paper(s) with human gold; this section turns on at 30" in off and "kappa" not in off
    on = section(anns, aids)
    assert "30 papers with human gold" in on and "kappa" in on and "human yes" in on
    assert "human note 0" in on and "why True" in on  # both sides' rationales on a disagreement


# --- judge borderline vs classifier confidence ------------------------------------------


def test_confidence_check_cells_errors_and_auroc():
    anns = [j(A, True, borderline=True), j(A, True),     # flagged; gold relevant
            j(B, False), j(B, False),                    # clear; gold not relevant
            j(C, True, borderline=True), j(C, False)]    # flagged; contested gold
    rec = {"eval_set": {"name": "s"}, "mode": "stored", "ts": "t",
           "predictions": {A: {"relevant": False, "confidence": 0.6},   # wrong, low
                           B: {"relevant": False, "confidence": 0.95},  # right, high
                           C: {"relevant": True, "confidence": 0.8},    # no gold
                           paper(1): {"relevant": True, "confidence": 0.5},  # not judged: left out
                           paper(2): {"relevant": True, "confidence": None}}}
    # A human label on A doesn't change the judge-gold error count.
    anns.append(make_annotation(A, "relevant", False, kind="human", labeller_id="x", run_id="h"))
    cc = jr.confidence_check(rec, index_annotations(anns), 0.9)
    assert set(cc.rows) == {A, B, C}
    cells = cc.cells()
    assert sorted(cells[(True, True)]) == sorted([A, C]) and cells[(False, False)] == [B]
    assert cc.error_rate(cells[(True, True)]) == (1, 1)  # C has no gold
    assert cc.auroc == pytest.approx(1.0) and cc.kappa == pytest.approx(1.0)


def test_latest_runs_one_per_set_and_mode_full_runs_only():
    def rec(name, mode, ts, **kw):
        return {"script": "eval_llm_classify", "schema": 2, "eval_set": {"name": name}, "mode": mode, "ts": ts,
                "limit": None, **kw}
    records = [rec("borderline-v1", "live", "1"), rec("borderline-v1", "live", "2"),
               rec("borderline-v1", "live", "3", limit=5), rec("random-relevant-v1", "stored", "1"),
               rec("borderline-v1", "stored", "1"), {**rec("borderline-v1", "live", "4"), "schema": 1},
               rec("llm-v1", "live", "9")]
    got = [(r["eval_set"]["name"], r["mode"], r["ts"]) for r in jr.latest_runs(records, jr.CONFIDENCE_SETS)]
    assert got == [("random-relevant-v1", "stored", "1"), ("borderline-v1", "stored", "1"),
                   ("borderline-v1", "live", "2")]
