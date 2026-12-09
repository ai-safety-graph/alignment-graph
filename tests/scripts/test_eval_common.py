from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from _eval_common import (  # noqa: E402
    RUN_LOG_SCHEMA,
    Counts,
    append_run_log,
    bootstrap_ci,
    build_run_record,
    ci_note_lines,
    collapsed_metrics,
    file_fingerprint,
    fmt_metric,
    fmt_tau,
    git_info,
    load_set_or_exit,
    metrics_dict,
    non_negative_int,
    outcome,
    prf1,
    truncate,
)
from _labels import gold_fields, make_annotation, make_set, resolve_set, save_set  # noqa: E402


class TestPrf1:
    def test_all_zero_is_zero_not_error(self):
        assert prf1(0, 0, 0) == (0.0, 0.0, 0.0)

    def test_no_true_positives(self):
        assert prf1(0, 3, 2) == (0.0, 0.0, 0.0)

    def test_no_predicted_positives(self):
        # precision is 0/0 -> 0.0; recall is 0/2
        assert prf1(0, 0, 2) == (0.0, 0.0, 0.0)

    def test_perfect(self):
        assert prf1(5, 0, 0) == (1.0, 1.0, 1.0)

    def test_known_values(self):
        p, r, f1 = prf1(6, 2, 4)
        assert p == pytest.approx(0.75)
        assert r == pytest.approx(0.6)
        assert f1 == pytest.approx(2 * 0.75 * 0.6 / 1.35)


def test_counts_addition_and_sum():
    total = sum([Counts(1, 0, 0, 0), Counts(0, 1, 0, 0), Counts(0, 0, 1, 2)], Counts())
    assert total == Counts(tp=1, fp=1, fn=1, tn=2)


def test_truncate():
    assert truncate("short", 10) == "short"
    assert truncate("a  b\n c", 10) == "a b c"
    assert truncate("abcdefghijk", 5) == "abcd…"
    assert truncate(None, 5) == ""


def test_load_set_or_exit(tmp_path: Path):
    with pytest.raises(SystemExit):
        load_set_or_exit(str(tmp_path / "missing.json"))
    bad = tmp_path / "bad.json"
    bad.write_text('{"name": "bad"}')
    with pytest.raises(SystemExit):
        load_set_or_exit(str(bad))
    empty = tmp_path / "empty.json"
    save_set(make_set("empty", description="d", sampling_frame="f", aids=[]), empty)
    with pytest.raises(SystemExit):
        load_set_or_exit(str(empty))
    ok = tmp_path / "ok.json"
    s = make_set("ok", description="d", sampling_frame="f", aids=["https://arxiv.org/abs/1"])
    save_set(s, ok)
    assert load_set_or_exit(str(ok)) == (s, ok)


@pytest.mark.parametrize(
    ("pred", "label", "expected"),
    [
        (True, True, Counts(tp=1)),
        (True, False, Counts(fp=1)),
        (False, True, Counts(fn=1)),
        (False, False, Counts(tn=1)),
    ],
)
def test_outcome(pred: bool, label: bool, expected: Counts):
    assert outcome(pred, label) == expected


def _mixed_items() -> list[Counts]:
    # 20 papers: 8 TP, 3 FP, 4 FN, 5 TN -> p=8/11, r=8/12
    return [Counts(tp=1)] * 8 + [Counts(fp=1)] * 3 + [Counts(fn=1)] * 4 + [Counts(tn=1)] * 5


class TestBootstrapCi:
    def test_deterministic_for_fixed_seed(self):
        items = _mixed_items()
        assert bootstrap_ci(items, n=300, seed=7) == bootstrap_ci(items, n=300, seed=7)

    def test_seed_changes_result(self):
        items = _mixed_items()
        assert bootstrap_ci(items, n=300, seed=1)["f1"] != bootstrap_ci(items, n=300, seed=2)["f1"]

    def test_bounds_bracket_point_estimate(self):
        items = _mixed_items()
        ci = bootstrap_ci(items, n=1000, seed=0)
        total = sum(items, Counts())
        for key, point in zip(("p", "r", "f1"), prf1(total.tp, total.fp, total.fn), strict=True):
            lo, hi = ci[key]
            assert 0.0 <= lo <= point <= hi <= 1.0
            assert hi - lo > 0.05  # 20 papers is not enough for a tight interval
        assert ci["n"] == 1000 and ci["seed"] == 0

    def test_all_correct_collapses(self):
        ci = bootstrap_ci([Counts(tp=1)] * 5 + [Counts(tn=1)] * 5, n=200, seed=0)
        assert ci["p"] == [1.0, 1.0] and ci["r"] == [1.0, 1.0] and ci["f1"] == [1.0, 1.0]

    def test_off(self):
        assert bootstrap_ci(_mixed_items(), n=0) is None
        assert bootstrap_ci([], n=100) is None

    def test_undefined_resamples_excluded_and_counted(self):
        # One predicted positive among 10 papers: ~35% of resamples draw no
        # predicted positive, so precision is 0/0 there.
        items = [Counts(tp=1)] + [Counts(fn=1)] * 4 + [Counts(tn=1)] * 5
        ci = bootstrap_ci(items, n=500, seed=0)
        assert 0 < ci["n_undefined"]["p"] < 500
        assert ci["p"] == [1.0, 1.0]  # whenever precision is defined it's 1, never a fake 0
        # recall is only undefined if a resample draws no labeled positives
        assert ci["n_undefined"]["r"] < ci["n_undefined"]["p"]
        # F1 = 2tp/(2tp+fp+fn) stays defined (as 0) when only precision isn't
        assert ci["n_undefined"]["f1"] == ci["n_undefined"]["r"]

    def test_resamples_items_not_decisions(self):
        # One paper holding all 10 tag decisions: every resample is that paper,
        # so there is no spread -- decisions within a paper aren't split up.
        ci = bootstrap_ci([Counts(tp=6, fp=2, fn=2)], n=100, seed=0)
        assert ci["p"] == [0.75, 0.75]

    def test_always_undefined_metric_is_none(self):
        ci = bootstrap_ci([Counts(tn=1)] * 4, n=50, seed=0)
        assert ci["p"] is None and ci["n_undefined"]["p"] == 50


def test_fmt_metric():
    ci = {"p": [0.41, 0.82], "r": None}
    assert fmt_metric("precision", 0.619, ci) == "precision=0.619 [0.41, 0.82]"
    assert fmt_metric("recall", 0.0, ci) == "recall=0.000 [n/a]"
    assert fmt_metric("f1", 0.5, None) == "f1=0.500"



def test_file_fingerprint(tmp_path: Path):
    f = tmp_path / "labels.json"
    f.write_bytes(b'{"a": 1}')
    fp = file_fingerprint(f)
    assert fp == {"path": str(f), "sha256": hashlib.sha256(b'{"a": 1}').hexdigest(), "bytes": 8}


def test_git_info_outside_repo(tmp_path: Path):
    assert git_info(cwd=tmp_path) == {"sha": None, "dirty": None}


def test_git_info_in_this_repo():
    info = git_info(cwd=Path(__file__).parent)
    if info["sha"] is None:
        pytest.skip("not running inside a git checkout")
    assert len(info["sha"]) == 40 and isinstance(info["dirty"], bool)


def test_metrics_dict():
    assert metrics_dict(Counts(tp=3, fp=1, fn=0, tn=2)) == {
        "p": 0.75, "r": 1.0, "f1": pytest.approx(6 / 7), "tp": 3, "fp": 1, "fn": 0, "tn": 2,
    }


_AID = "https://arxiv.org/abs/2401.00001"


def _gold() -> dict:
    ann = make_annotation(_AID, "relevant", True, kind="llm", labeller_id="m", run_id="r")
    return gold_fields([resolve_set([_AID], [ann], "relevant")])


def _record(tmp_path: Path, **overrides) -> dict:
    eval_set = tmp_path / "eval.json"
    save_set(make_set("t-v1", description="d", sampling_frame="f", aids=[_AID]), eval_set)
    kwargs = dict(
        eval_set_path=eval_set,
        eval_set_name="t-v1",
        n_papers=1,
        gold=_gold(),
        prompt_sha="abc123",
        predictions={_AID: {"relevant": True}},
        metrics={"relevance": metrics_dict(Counts(tp=1))},
        ci={"relevance": bootstrap_ci([Counts(tp=1)], n=10)},
        misclassified={"relevance": {"fp": [], "fn": []}},
        extra={"model": "m", "limit": 3},
        git={"sha": "abc", "dirty": False},
        now=datetime(2026, 11, 26, 14, 2, 11, tzinfo=UTC),
    )
    kwargs.update(overrides)
    return build_run_record("eval_llm_classify", **kwargs)


class TestRunRecord:
    def test_shape(self, tmp_path: Path):
        rec = _record(tmp_path)
        assert rec["schema"] == RUN_LOG_SCHEMA
        assert rec["ts"] == "2026-11-26T14:02:11Z"
        assert rec["script"] == "eval_llm_classify"
        assert rec["git"] == {"sha": "abc", "dirty": False}
        assert RUN_LOG_SCHEMA == 2
        assert set(rec["eval_set"]) == {"name", "path", "sha256", "bytes", "n_papers"}
        assert rec["eval_set"]["name"] == "t-v1"
        assert rec["eval_set"]["path"] == str(tmp_path / "eval.json")  # outside the repo: kept as given
        assert rec["eval_set"]["n_papers"] == 1 and rec["eval_set"]["bytes"] > 0
        assert {"metrics", "ci", "misclassified"} <= set(rec)
        assert rec["model"] == "m" and rec["limit"] == 3

    def test_records_gold_provenance_prompt_and_predictions(self, tmp_path: Path):
        rec = _record(tmp_path)
        assert rec["gold_policy"] == "prefer-human"
        assert rec["gold_rubric_sha"] is None
        assert rec["label_sources"]["relevant"]["llm-single"] == 1
        assert rec["label_sources"]["relevant"]["contested"] == 0
        assert len(rec["gold_sha"]["relevant"]) == 64
        assert rec["prompt_sha"] == "abc123"
        assert rec["predictions"] == {_AID: {"relevant": True}}

    def test_incomplete_gold_is_rejected(self, tmp_path: Path):
        with pytest.raises(ValueError, match="gold"):
            _record(tmp_path, gold={"gold_policy": "prefer-human"})

    def test_json_round_trip(self, tmp_path: Path):
        rec = _record(tmp_path)
        assert json.loads(json.dumps(rec)) == rec

    def test_extra_cannot_overwrite_core_fields(self, tmp_path: Path):
        with pytest.raises(ValueError):
            _record(tmp_path, extra={"metrics": {}})
        with pytest.raises(ValueError):
            _record(tmp_path, extra={"prompt_sha": "x"})

    def test_append_writes_one_line_per_run(self, tmp_path: Path):
        log = tmp_path / "nested" / "eval_runs.jsonl"
        append_run_log(_record(tmp_path), log)
        append_run_log(_record(tmp_path, extra={"model": "other"}), log)
        lines = log.read_text().splitlines()
        assert len(lines) == 2
        assert [json.loads(line)["model"] for line in lines] == ["m", "other"]



class TestCollapsedCi:
    def test_flags_only_zero_width_metrics(self):
        ci = {"p": [0.4, 0.82], "r": [1.0, 1.0], "f1": [0.57, 0.9]}
        assert collapsed_metrics(ci) == {"recall": 1.0}

    def test_skips_none_and_off(self):
        assert collapsed_metrics({"p": None, "r": [0.2, 0.5], "f1": [0.3, 0.6]}) == {}
        assert collapsed_metrics(None) == {}
        assert ci_note_lines(None) == []

    def test_note_lines_from_real_bootstrap(self):
        # 13/13 recall, as in the filter eval's best tau: recall can't vary.
        items = [Counts(tp=1)] * 13 + [Counts(fp=1)] * 8 + [Counts(tn=1)] * 9
        lines = ci_note_lines(bootstrap_ci(items, n=200, seed=0))
        assert len(lines) == 2
        assert "recall CI has zero width at 1.00 (no errors of that kind" in lines[1]

    def test_collapse_at_zero_is_not_called_error_free(self):
        # Every relevant paper missed: recall and f1 stuck at 0 -- all errors, no hits.
        lines = ci_note_lines(bootstrap_ci([Counts(fn=1)] * 3 + [Counts(tn=1)] * 3, n=100, seed=0))
        assert len(lines) == 2
        assert "recall, f1 CIs have zero width at 0.00 (no correct hits" in lines[1]
        assert "no errors" not in lines[1]

    def test_mixed_collapse_values_get_separate_notes(self):
        ci = {"p": [1.0, 1.0], "r": [0.0, 0.0], "f1": [0.5, 0.5], "n": 10, "seed": 0, "alpha": 0.05,
              "n_undefined": {"p": 0, "r": 0, "f1": 0}}
        notes = ci_note_lines(ci)[1:]
        assert len(notes) == 3
        assert "precision CI has zero width at 1.00 (no errors" in notes[0]
        assert "recall CI has zero width at 0.00 (no correct hits" in notes[1]
        assert "f1 CI has zero width at 0.50 (every resample gave the same value" in notes[2]

    def test_no_warning_when_intervals_have_width(self):
        assert len(ci_note_lines(bootstrap_ci(_mixed_items(), n=200, seed=0))) == 1



class TestFmtTau:
    def test_three_decimals_when_exact(self):
        assert fmt_tau(0.9) == "0.900"
        assert fmt_tau(0.93) == "0.930"

    def test_keeps_fourth_decimal(self):
        assert fmt_tau(0.9004) == "0.9004"
        assert fmt_tau(0.8805) == "0.8805"

    def test_distinct_sweep_taus_get_distinct_keys(self):
        # The run log keys results by fmt_tau; a fine sweep must not collide.
        taus = [round(0.88 + i * 0.0005, 4) for i in range(41)]
        assert len({fmt_tau(t) for t in taus}) == len(taus)

    def test_float_noise_is_rounded_away(self):
        assert fmt_tau(0.1 + 0.8) == "0.900"


def test_non_negative_int():
    assert non_negative_int("0") == 0
    assert non_negative_int("200") == 200
    with pytest.raises(argparse.ArgumentTypeError):
        non_negative_int("-1")


def test_run_record_set_path_is_repo_relative():
    from _labels import set_path
    rec = build_run_record(
        "eval_filter", eval_set_path=set_path("relevance-v1"), eval_set_name="relevance-v1", n_papers=0,
        gold=_gold(), prompt_sha=None, predictions={}, metrics={}, ci=None, misclassified={},
        git={"sha": None, "dirty": None},
    )
    assert rec["eval_set"]["path"] == "evals/sets/relevance-v1.json"
