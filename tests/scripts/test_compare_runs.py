from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from _eval_common import Counts, mcnemar_exact, paired_bootstrap_ci  # noqa: E402
from _llm_cache import LlmCache  # noqa: E402
from compare_runs import (  # noqa: E402
    Arm,
    CompareError,
    apply_policy,
    arm_from_ab,
    arm_from_cache,
    arm_from_record,
    compare,
    default_noise,
    find_run,
    resolve_review,
    selection_warning,
    verdict_lines,
)

M, S = "gpt-5.6-luna", "65f1c34e2cf6"


# --- McNemar ------------------------------------------------------------------


@pytest.mark.parametrize("b, c, p", [
    (0, 0, 1.0),
    (0, 5, 0.0625),          # 2 * (1/2)^5
    (1, 9, 22 / 1024),       # 2 * (1 + 10) / 2^10 = 0.021484375
    (5, 5, 1.0),             # capped at 1
    (2, 8, 2 * 56 / 1024),   # 2 * (1 + 10 + 45) / 2^10 = 0.109375
    (0, 1, 1.0),
])
def test_mcnemar_known_values(b, c, p):
    assert mcnemar_exact(b, c) == pytest.approx(p)


def test_mcnemar_is_symmetric():
    for b, c in ((1, 9), (3, 7), (0, 6)):
        assert mcnemar_exact(b, c) == mcnemar_exact(c, b)


def test_mcnemar_rejects_negative():
    with pytest.raises(ValueError):
        mcnemar_exact(-1, 2)


# --- paired bootstrap -----------------------------------------------------------


def _mixed():
    return [Counts(tp=1), Counts(fp=1), Counts(fn=1), Counts(tn=1), Counts(tp=1), Counts(tp=1)]


def test_paired_bootstrap_identical_arms_is_zero():
    items = _mixed()
    ci = paired_bootstrap_ci([(x, x) for x in items], n=300, seed=1)
    assert ci["p"] == [0.0, 0.0] and ci["r"] == [0.0, 0.0] and ci["f1"] == [0.0, 0.0]


def test_paired_bootstrap_uniform_change_has_known_delta():
    # Every paper: A has a hit and a false positive, B only the hit. Every
    # resample has precision 0.5 -> 1.0, recall 1 -> 1, F1 2/3 -> 1.
    pairs = [(Counts(tp=1, fp=1), Counts(tp=1, tn=1))] * 10
    ci = paired_bootstrap_ci(pairs, n=200, seed=0)
    assert ci["p"] == [pytest.approx(0.5), pytest.approx(0.5)]
    assert ci["r"] == [0.0, 0.0]
    assert ci["f1"] == [pytest.approx(1 - 2 / 3), pytest.approx(1 - 2 / 3)]


def test_paired_bootstrap_deterministic_and_brackets_point():
    a = _mixed()
    b = [Counts(tp=1), Counts(tn=1), Counts(fn=1), Counts(tn=1), Counts(tp=1), Counts(fn=1)]
    pairs = list(zip(a, b, strict=True))
    ci1 = paired_bootstrap_ci(pairs, n=500, seed=7)
    assert ci1 == paired_bootstrap_ci(pairs, n=500, seed=7)
    assert ci1["p"][0] <= 0.25 <= ci1["p"][1]  # 3/4 -> 2/2: +0.25


def test_paired_bootstrap_counts_undefined():
    # B never predicts positive: precision undefined for B in every resample.
    pairs = [(Counts(tp=1), Counts(fn=1))] * 4
    ci = paired_bootstrap_ci(pairs, n=50, seed=0)
    assert ci["p"] is None and ci["n_undefined"]["p"] == 50
    assert ci["r"] == [-1.0, -1.0]


def test_paired_bootstrap_off():
    assert paired_bootstrap_ci([], n=10) is None
    assert paired_bootstrap_ci([(Counts(), Counts())], n=0) is None


# --- arms -------------------------------------------------------------------------


def _record(**kw):
    rec = {"schema": 2, "ts": "t1", "script": "eval_llm_classify", "mode": "live", "prompt_sha": S,
           "model": M, "eval_set": {"name": "set-x", "sha256": "abc"},
           "predictions": {"a": {"relevant": True}, "b": {"relevant": False}}}
    rec.update(kw)
    return rec


def test_record_arm():
    arm = arm_from_record(_record(), set_name="set-x", set_sha="abc", label="run:1")
    assert arm.verdicts == {"a": True, "b": False}


@pytest.mark.parametrize("kw, msg", [
    ({"schema": 1}, "schema"),
    ({"script": "eval_filter"}, "eval_filter"),
    ({"eval_set": {"name": "set-y", "sha256": "abc"}}, "never pooled"),
    ({"eval_set": {"name": "set-x", "sha256": "zzz"}}, "changed"),
])
def test_record_arm_refusals(kw, msg):
    with pytest.raises(CompareError, match=msg):
        arm_from_record(_record(**kw), set_name="set-x", set_sha="abc", label="run:1")


def test_find_run_by_line_and_ts():
    recs = [None, _record(ts="t1"), _record(ts="t2"), _record(ts="t2")]
    assert find_run(recs, "1")["ts"] == "t1"
    assert find_run(recs, "t1")["ts"] == "t1"
    with pytest.raises(CompareError):
        find_run(recs, "t2")
    with pytest.raises(CompareError):
        find_run(recs, "0")
    with pytest.raises(CompareError):
        find_run(recs, "9")


@pytest.mark.parametrize("policy, votes, expected", [
    ("single", [True, False, False], True),
    ("agree2", [True, True], True),
    ("agree2", [True, False], False),
    ("agree2", [False, True], False),
    ("agree2", [False, False], False),
    ("majority3", [True, False, True], True),
    ("majority3", [False, True, False], False),
    ("majority3", [True, True, False], True),
    ("review2", [True, True], True),
    ("review2", [False, False], False),
    ("review2", [True, False], None),
    ("review2", [False, True], None),
])
def test_apply_policy(policy, votes, expected):
    assert apply_policy(policy, votes) is expected


def test_apply_policy_needs_enough_repeats():
    with pytest.raises(CompareError):
        apply_policy("majority3", [True, True])


def _cache(tmp_path, table):
    c = LlmCache(tmp_path)
    for aid, votes in table.items():
        for r, v in enumerate(votes):
            c.put(M, S, aid, r, {"relevant": v, "tags": [], "confidence": 0.9, "reason": ""})
    return c


TABLE = {"a": [True, True, True], "b": [True, False, True], "c": [False, True, False],
         "d": [False, False, False], "e": [True, False]}


def test_policy_arms_from_cache(tmp_path):
    c = _cache(tmp_path, TABLE)
    aids = list(TABLE)
    single = arm_from_cache(c, aids, model=M, sha=S, label="s", policy="single")
    assert single.verdicts == {"a": True, "b": True, "c": False, "d": False, "e": True}
    agree = arm_from_cache(c, aids, model=M, sha=S, label="g", policy="agree2")
    assert agree.verdicts == {"a": True, "b": False, "c": False, "d": False, "e": False}
    maj = arm_from_cache(c, aids, model=M, sha=S, label="m", policy="majority3")
    assert maj.verdicts == {"a": True, "b": True, "c": False, "d": False}
    assert maj.meta["missing"] == 1  # e has only 2 repeats
    rev = arm_from_cache(c, aids, model=M, sha=S, label="r", policy="review2")
    assert rev.verdicts == {"a": True, "d": False}
    assert rev.needs_review == ["b", "c", "e"]
    r1 = arm_from_cache(c, aids + ["zz"], model=M, sha=S, label="c1", repeat=1)
    assert r1.verdicts["b"] is False and r1.meta["missing"] == 1


def test_unknown_policy(tmp_path):
    with pytest.raises(CompareError):
        arm_from_cache(LlmCache(tmp_path), ["a"], model=M, sha=S, label="x", policy="vote5")


def test_ab_arm(tmp_path):
    path = tmp_path / "ab.jsonl"
    rows = [{"id": "a", "group": "sample", "old": {"relevant": False}, "new": {"relevant": True}},
            {"id": "b", "group": "sample", "old": {"relevant": True}, "new": {"error": "x"}},
            {"id": "z", "group": "known", "old": {"relevant": True}, "new": {"relevant": True}}]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    aids = ["a", "b"]
    assert arm_from_ab(path, "stored", aids, label="s").verdicts == {"a": True, "b": True}
    assert arm_from_ab(path, "old", aids, label="o").verdicts == {"a": False, "b": True}
    new = arm_from_ab(path, "new", aids, label="n")
    assert new.verdicts == {"a": True} and new.meta["errors"] == 1
    with pytest.raises(CompareError):
        arm_from_ab(path, "newest", aids, label="x")


# --- compare -------------------------------------------------------------------------


def test_compare_counts_and_tests():
    gold = {"a": True, "b": True, "c": False, "d": False, "e": True}
    a = Arm("A", {"a": True, "b": True, "c": True, "d": False, "e": False, "x": True})
    b = Arm("B", {"a": True, "b": False, "c": False, "d": False, "e": True, "y": False})
    rep = compare(a, b, gold, n_boot=100)
    assert (rep["n_common"], rep["only_a"], rep["only_b"], rep["n_scored"]) == (5, 1, 1, 5)
    assert rep["transitions"] == {"TT": 1, "TF": 2, "FT": 1, "FF": 1}
    assert rep["flips"] == 3 and rep["flip_rate"] == pytest.approx(0.6)
    # A is wrong on c (fp) and e (fn); B is wrong on b (fn).
    assert rep["correctness"] == {"a_right_b_wrong": 1, "a_wrong_b_right": 2, "mcnemar_p": pytest.approx(1.0)}
    assert rep["a"]["counts"] == Counts(tp=2, fp=1, fn=1, tn=1)
    assert rep["b"]["counts"] == Counts(tp=2, fp=0, fn=1, tn=2)
    assert rep["delta"]["p"] == pytest.approx(1 - 2 / 3)
    assert rep["delta"]["r"] == pytest.approx(0.0)


def test_compare_review_queue_and_decided_subset():
    gold = {"a": True, "b": False, "c": True, "d": False}
    single = Arm("single", {"a": True, "b": True, "c": False, "d": False})
    rev = Arm("review2", {"a": True, "d": False}, needs_review=["b", "c"])
    rep = compare(single, rev, gold, n_boot=0)
    assert rep["n_common"] == 2 and rep["ci"] is None
    assert rep["review"]["b"] == {"n": 2, "coverage": 0.5, "resolution": None, "gold_relevant": 1,
                                  "gold_not_relevant": 1, "no_gold": 0}
    assert "a" not in rep["review"]


def test_verdict_lines_against_noise_floor():
    gold = {str(i): i % 2 == 0 for i in range(40)}
    a = Arm("A", {k: True for k in gold})          # all relevant: 20 fp
    b = Arm("B", dict(gold))                       # perfect
    rep = compare(a, b, gold, n_boot=200)
    noise = compare(a, a, gold, n_boot=200)
    lines = verdict_lines(rep, noise)
    assert "significant at 0.05" in lines[0] and "not" not in lines[0]
    assert "CI excludes 0" in lines[1]          # precision 0.5 -> 1.0
    assert "not distinguishable" in lines[2]    # recall 1 -> 1
    assert lines[-1] == "flip rate 50.0% vs noise floor 0.0%"


def test_selection_warning_only_for_stored_arm_on_selected_frame():
    stored = Arm("run:6", {}, meta={"mode": "stored"})
    fresh = Arm("run:9", {}, meta={"mode": "live"})
    frame = "papers WHERE llm_relevant AND summary IS NOT NULL"
    assert "run:6" in selection_warning([stored, fresh], frame)
    assert "ab:stored" in selection_warning([Arm("ab:stored", {}), fresh], frame)
    assert selection_warning([fresh, fresh], frame) is None
    assert selection_warning([stored, fresh], "Groups (ab-flip 13, ...)") is None


def test_review_queue_resolution_compares_all_papers():
    gold = {"a": True, "b": False, "c": True, "d": False, "e": True}
    single = Arm("single", {"a": True, "b": True, "c": False, "d": False, "e": True})
    rev = Arm("review2", {"a": True, "d": False, "e": True}, needs_review=["b", "c"])
    oracle = resolve_review(rev, gold, "oracle")
    assert oracle.verdicts == {"a": True, "b": False, "c": True, "d": False, "e": True}
    assert resolve_review(rev, gold, "reject").verdicts["c"] is False
    assert resolve_review(rev, gold, "accept").verdicts["b"] is True
    rep = compare(single, oracle, gold, n_boot=0)
    assert rep["n_common"] == 5  # every paper, not just the decided ones
    assert rep["correctness"]["a_wrong_b_right"] == 2  # the reviewer fixes b and c
    assert rep["review"]["b"]["coverage"] == pytest.approx(3 / 5)
    assert rep["review"]["b"]["resolution"] == "oracle"


def test_undefined_metric_gives_no_fake_delta():
    gold = {"a": True, "b": True}
    rep = compare(Arm("A", {"a": True, "b": True}), Arm("B", {"a": False, "b": False}), gold, n_boot=50)
    assert rep["b"]["p"] is None and rep["delta"]["p"] is None
    assert rep["delta"]["r"] == pytest.approx(-1.0)
    assert "Δ precision n/a" in verdict_lines(rep, None)[1]


def test_verdict_within_noise_floor():
    gold = {str(i): i % 2 == 0 for i in range(40)}
    a = Arm("A", {k: True for k in gold})
    b = Arm("B", dict(gold))
    rep = compare(a, b, gold, n_boot=200)
    # a "noise" pair showing the very same change: the gain is within it
    lines = verdict_lines(rep, compare(a, b, gold, n_boot=200))
    assert "within the noise floor" in lines[1]


def test_default_noise_needs_matching_prompt_and_full_repeats(tmp_path):
    c = _cache(tmp_path, {"a": [True, False], "b": [True, True], "c": [False]})
    meta = {"model": M, "prompt_sha": S}
    a = Arm("policy:single", {"a": True, "b": True}, meta=meta)
    b = Arm("policy:agree2", {"a": False, "b": True}, meta=meta)
    c0, c1 = default_noise(a, b, c, ["a", "b", "c"], model=M, sha=S)
    assert set(c0.verdicts) == {"a", "b"}  # only the papers A and B paired
    assert c1.verdicts == {"a": False, "b": True}
    other = Arm("run:6", {"a": True, "b": True}, meta={"model": M, "prompt_sha": None})
    assert default_noise(other, b, c, ["a", "b"], model=M, sha=S) is None
    with_c = Arm("x", {"a": True, "c": True}, meta=meta)
    assert default_noise(with_c, with_c, c, ["a", "c"], model=M, sha=S) is None  # c lacks repeat 1


def test_default_noise_includes_the_review_queue(tmp_path):
    c = _cache(tmp_path, {"a": [True, False], "b": [True, True]})
    meta = {"model": M, "prompt_sha": S}
    single = Arm("policy:single", {"a": True, "b": True}, meta=meta)
    review = Arm("policy:review2", {"b": True}, needs_review=["a"], meta=meta)
    c0, c1 = default_noise(single, review, c, ["a", "b"], model=M, sha=S)
    assert c0.verdicts["a"] != c1.verdicts["a"]  # the disagreeing paper is in the floor


# --- live prompt variants ----------------------------------------------------------

import argparse  # noqa: E402
import subprocess  # noqa: E402
import types  # noqa: E402

import compare_runs  # noqa: E402

FAKE_CLASSIFIER = '''SYSTEM_PROMPT = "PROMPT-{v}"
_RESPONSE_JSON_SCHEMA = {{"name": "x", "schema": {{"properties": {{"reason": {{}}, "relevant": {{}}}}}}}}
'''


def test_load_variant_from_git_ref(tmp_path, monkeypatch):
    from aisafety_pipeline.llm_classify import prompt_sha

    def git(*a):
        subprocess.run(["git", *a], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    path = tmp_path / compare_runs.CLASSIFIER_PATH
    path.parent.mkdir(parents=True)
    for v in ("one", "two"):
        path.write_text(FAKE_CLASSIFIER.format(v=v))
        git("add", ".")
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", v)
    made = []
    real_ntf = compare_runs.tempfile.NamedTemporaryFile

    def spy(*a, **kw):
        f = real_ntf(*a, **kw)
        made.append(Path(f.name))
        return f

    monkeypatch.setattr(compare_runs.tempfile, "NamedTemporaryFile", spy)
    old = compare_runs.load_variant("HEAD~1", repo=tmp_path)
    new = compare_runs.load_variant("HEAD", repo=tmp_path)
    assert (old.SYSTEM_PROMPT, new.SYSTEM_PROMPT) == ("PROMPT-one", "PROMPT-two")
    assert compare_runs.variant_sha(old) == prompt_sha("PROMPT-one", old._RESPONSE_JSON_SCHEMA)
    assert compare_runs.variant_sha(old) != compare_runs.variant_sha(new)
    assert len(made) == 2 and not any(f.exists() for f in made)  # temp sources are removed
    with pytest.raises(CompareError, match="git show failed"):
        compare_runs.load_variant("no-such-ref", repo=tmp_path)


def _fake_module(prompt, verdict, calls):
    def classify_paper(title, abstract, *, model):
        calls.append((prompt, title))
        return (types.SimpleNamespace(relevant=verdict(title), tags=[], confidence=0.9, reason=""),
                types.SimpleNamespace(prompt_tokens=10, cached_tokens=0, completion_tokens=2))
    return types.SimpleNamespace(SYSTEM_PROMPT=prompt, _RESPONSE_JSON_SCHEMA={"s": 1}, classify_paper=classify_paper)


def _live_args(**kw):
    ns = dict(live=["A", "B"], repeats=1, dry_run=False, db=None, model=M)
    ns.update(kw)
    return argparse.Namespace(**ns)


def test_run_live_dry_run_and_cache(tmp_path, monkeypatch):
    calls: list = []
    mods = {"A": _fake_module("pa", lambda t: True, calls), "B": _fake_module("pb", lambda t: t == "a", calls)}
    monkeypatch.setattr(compare_runs, "load_variant", lambda ref: mods[ref])
    monkeypatch.setattr(compare_runs, "fetch_texts", lambda db, aids: {x: (x, "abs") for x in aids})
    cache = LlmCache(tmp_path)
    aids = ["a", "b", "c"]

    assert compare_runs.run_live(_live_args(dry_run=True), cache, aids) is None
    assert calls == [] and not list(tmp_path.rglob("*.jsonl"))

    a, b, noise = compare_runs.run_live(_live_args(repeats=2), cache, aids)
    assert len(calls) == 12  # 2 prompts x 3 papers x 2 repeats
    assert a.verdicts == {"a": True, "b": True, "c": True}
    assert b.verdicts == {"a": True, "b": False, "c": False}
    assert noise is not None and noise[0].label.endswith("r0") and noise[1].label.endswith("r1")

    calls.clear()
    compare_runs.run_live(_live_args(repeats=2), cache, aids)
    assert calls == []  # everything cached: $0


def test_run_live_same_prompt_compares_repeats(tmp_path, monkeypatch):
    calls: list = []
    mod = _fake_module("same", lambda t: True, calls)
    monkeypatch.setattr(compare_runs, "load_variant", lambda ref: mod)
    monkeypatch.setattr(compare_runs, "fetch_texts", lambda db, aids: {x: (x, "abs") for x in aids})
    a, b, noise = compare_runs.run_live(_live_args(live=["A", "B"]), LlmCache(tmp_path), ["a", "b"])
    assert len(calls) == 4  # one prompt, repeats raised to 2
    assert a.label.endswith("r0") and b.label.endswith("r1") and noise is None


def test_mixed_gold_refused_only_on_compared_papers():
    from _labels import make_annotation, resolve_set
    from compare_runs import mixed_gold_message

    a1, a2 = "https://arxiv.org/abs/2601.00001", "https://arxiv.org/abs/2601.00002"
    def judge(aid):
        return make_annotation(aid, "relevant", True, kind="llm", labeller_id="m", run_id="r", prompt_sha="p",
                               rubric_sha="s")
    anns = [judge(a1), judge(a2), make_annotation(a2, "relevant", False, kind="human", labeller_id="x", run_id="h")]
    rs = resolve_set([a1, a2], anns, "relevant")
    assert rs.mixed and not rs.restrict({a1}).mixed
    assert "1 human and 1 LLM" in mixed_gold_message(rs)
