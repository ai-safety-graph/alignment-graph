import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import make_review_split_set as m  # noqa: E402

A = "https://arxiv.org/abs/2601.00001"
B = "https://arxiv.org/abs/2601.00002"
C = "https://arxiv.org/abs/2601.00003"


def rec(name, split, *, repeats=3, mode="live", ts="2026-12-10T15:00:00Z"):
    return {"script": "eval_llm_classify", "schema": 2, "eval_set": {"name": name}, "mode": mode,
            "repeats": repeats, "ts": ts, "limit": None, "metrics": {"flip": {"split_aids": split}}}


@pytest.fixture
def sets(monkeypatch):
    titles = {"random-relevant-v1": {A: "a", B: "b"}, "borderline-v1": {B: "b", C: "c"}}
    monkeypatch.setattr(m, "load_set", lambda name: {"titles": titles[name]})


def test_union_with_joined_strata(sets):
    records = [rec("random-relevant-v1", [B, A]), rec("borderline-v1", [C, B]),
               rec("borderline-v1", [A], repeats=1), rec("borderline-v1", [A], ts="2026-12-09T00:00:00Z"),
               {**rec("borderline-v1", [A]), "limit": 5}]
    s = m.build(records)
    assert s["aids"] == [A, B, C]
    assert s["strata"] == {A: "random-relevant-v1", B: "random-relevant-v1+borderline-v1", C: "borderline-v1"}
    assert s["titles"] == {A: "a", B: "b", C: "c"}
    assert s["created"] == "2026-12-10T00:00:00Z"


def test_missing_or_ambiguous_run_is_an_error(sets):
    with pytest.raises(SystemExit, match="no 3-repeat run"):
        m.build([rec("random-relevant-v1", [A])])
    with pytest.raises(SystemExit, match="more than one"):
        m.build([rec("random-relevant-v1", [A]), rec("random-relevant-v1", [B]), rec("borderline-v1", [C])])
