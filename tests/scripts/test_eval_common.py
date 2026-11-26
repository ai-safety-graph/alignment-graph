from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from _eval_common import Counts, load_eval_set_or_exit, outcome, prf1, truncate  # noqa: E402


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
