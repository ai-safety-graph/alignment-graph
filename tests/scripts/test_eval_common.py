from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from _eval_common import (  # noqa: E402
    Counts,
    bootstrap_ci,
    fmt_metric,
    load_eval_set_or_exit,
    outcome,
    prf1,
    truncate,
)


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


def test_load_eval_set_or_exit(tmp_path: Path):
    with pytest.raises(SystemExit):
        load_eval_set_or_exit(tmp_path / "missing.json", "builder.py")
    empty = tmp_path / "empty.json"
    empty.write_text("{}")
    with pytest.raises(SystemExit):
        load_eval_set_or_exit(empty, "builder.py")
    ok = tmp_path / "ok.json"
    ok.write_text('{"a": {"relevant": true}}')
    assert load_eval_set_or_exit(ok, "builder.py") == {"a": {"relevant": True}}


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
