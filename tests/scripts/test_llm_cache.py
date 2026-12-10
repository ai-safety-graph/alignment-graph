from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from _eval_common import auroc, flip_stats  # noqa: E402
from _llm_cache import LlmCache, classify_with_cache, count_misses, import_skip_reason  # noqa: E402
from eval_llm_classify import error_signals  # noqa: E402

M, S = "gpt-5.6-luna", "65f1c34e2cf6"


def _pred(rel=True, conf=0.9):
    return {"relevant": rel, "tags": ["interpretability"] if rel else [], "confidence": conf, "reason": "r"}


def _record(**kw):
    rec = {"schema": 2, "ts": "2026-12-10T14:28:12Z", "script": "eval_llm_classify", "mode": "live",
           "prompt_sha": S, "model": M,
           "predictions": {"a": _pred(True), "b": _pred(False)},
           "eval_set": {"name": "x"}}
    rec.update(kw)
    return rec


def test_roundtrip_survives_reload(tmp_path):
    LlmCache(tmp_path).put(M, S, "a", 0, _pred(), usage={"prompt": 1, "cached": 0, "completion": 2})
    assert LlmCache(tmp_path).get(M, S, "a", 0) == _pred()
    assert LlmCache(tmp_path).get(M, S, "a", 1) is None
    assert LlmCache(tmp_path).get(M, "other", "a", 0) is None


def test_put_never_overwrites(tmp_path):
    c = LlmCache(tmp_path)
    assert c.put(M, S, "a", 0, _pred(True)) is True
    assert c.put(M, S, "a", 0, _pred(False)) is False
    assert LlmCache(tmp_path).get(M, S, "a", 0)["relevant"] is True
    assert len(c.path(M, S).read_text().splitlines()) == 1


def test_put_keeps_only_prediction_fields(tmp_path):
    c = LlmCache(tmp_path)
    c.put(M, S, "a", 0, {**_pred(), "prompt_sha": None, "model": "m"})
    assert set(c.get(M, S, "a", 0)) == {"relevant", "tags", "confidence", "reason"}


def test_model_name_is_a_safe_path_component(tmp_path):
    c = LlmCache(tmp_path)
    c.put("org/model:1", S, "a", 0, _pred())
    assert c.path("org/model:1", S).parent.parent == tmp_path


def test_distinct_model_names_never_share_a_file(tmp_path):
    c = LlmCache(tmp_path)
    assert c.path("org/m", S) != c.path("org_m", S)
    assert c.path(M, S) == tmp_path / M / f"{S}.jsonl"  # plain names are unchanged
    with pytest.raises(ValueError):
        c.path("..", S)


def test_repeats_stop_at_first_gap(tmp_path):
    c = LlmCache(tmp_path)
    c.put(M, S, "a", 0, _pred(True))
    c.put(M, S, "a", 2, _pred(False))
    assert [p["relevant"] for p in c.repeats(M, S, "a")] == [True]


@pytest.mark.parametrize("kw, reason", [
    ({"schema": 1}, "schema"),
    ({"mode": "stored"}, "mode"),
    ({"script": "eval_filter"}, "script"),
    ({"prompt_sha": None}, "prompt_sha"),
    ({"predictions": {}}, "predictions"),
    ({"cache": {"hits": 1, "api_calls": 1}, "repeats": 3}, "through the cache"),
    ({"repeats": 1}, "through the cache"),
])
def test_import_skips_ineligible_records(kw, reason):
    assert reason in import_skip_reason(_record(**kw))


def test_record_without_mode_predates_stored_and_is_live():
    rec = _record()
    del rec["mode"]
    assert import_skip_reason(rec) is None


def test_import_is_idempotent_and_fills_next_free_repeat(tmp_path):
    c = LlmCache(tmp_path)
    assert c.import_run_record(_record()) == 2
    assert c.import_run_record(_record()) == "already imported"
    assert LlmCache(tmp_path).import_run_record(_record()) == "already imported"
    later = _record(ts="2026-12-11T00:00:00Z", predictions={"a": _pred(False)})
    assert c.import_run_record(later) == 1
    assert [p["relevant"] for p in c.repeats(M, S, "a")] == [True, False]
    assert c.get(M, S, "a", 0)["relevant"] is True


class FakeClassify:
    def __init__(self, verdicts=None, fail=()):
        self.calls = 0
        self.verdicts = iter(verdicts or [])
        self.fail = set(fail)

    def __call__(self, title, abstract):
        self.calls += 1
        if title in self.fail:
            raise RuntimeError("boom")
        return _pred(next(self.verdicts, True)), {"prompt": 10, "cached": 4, "completion": 3}


TEXTS = {"a": ("a", "x"), "b": ("b", "y")}


def test_full_cache_hit_makes_no_calls(tmp_path):
    c = LlmCache(tmp_path)
    first = FakeClassify([True, False, False, False])
    run = classify_with_cache(c, ["a", "b"], TEXTS, model=M, sha=S, repeats=2, classify=first)
    assert (first.calls, run.api_calls, run.hits) == (4, 4, 0)
    assert run.usage == {"prompt": 40, "cached": 16, "completion": 12}
    again = FakeClassify()
    run2 = classify_with_cache(LlmCache(tmp_path), ["a", "b"], TEXTS, model=M, sha=S, repeats=2, classify=again)
    assert (again.calls, run2.api_calls, run2.hits) == (0, 0, 4)
    assert run2.usage == {"prompt": 0, "cached": 0, "completion": 0}
    assert [p["relevant"] for p in run2.predictions["a"]] == [True, False]


def test_only_misses_are_called(tmp_path):
    c = LlmCache(tmp_path)
    c.import_run_record(_record())
    assert count_misses(c, ["a", "b"], model=M, sha=S, repeats=3) == 4
    fake = FakeClassify()
    run = classify_with_cache(c, ["a", "b"], TEXTS, model=M, sha=S, repeats=3, classify=fake)
    assert (fake.calls, run.hits) == (4, 2)
    assert run.predictions["b"][0]["relevant"] is False  # the seeded repeat 0


def test_failed_paper_is_an_error_but_its_good_repeats_stay_cached(tmp_path):
    c = LlmCache(tmp_path)
    c.put(M, S, "a", 0, _pred())
    run = classify_with_cache(c, ["a", "b"], TEXTS, model=M, sha=S, repeats=2, classify=FakeClassify(fail={"a"}))
    assert set(run.errors) == {"a"}
    assert run.predictions["a"][0] is not None and run.predictions["a"][1] is None
    assert len(run.predictions["b"]) == 2
    assert c.get(M, S, "a", 0) is not None


def test_flip_stats():
    st = flip_stats({"a": [True, True, True], "b": [True, False, True], "c": [False, False, True], "d": [True]})
    assert (st["n"], st["split"], st["unanimous"], st["repeats"]) == (3, 2, 1, 3)
    assert st["flip_rate"] == pytest.approx(2 / 3)
    assert st["pair01"] == {"flips": 1, "rate": pytest.approx(1 / 3)}
    assert st["split_aids"] == ["b", "c"]
    assert flip_stats({})["flip_rate"] is None


def test_auroc_known_values():
    assert auroc([0.9, 0.8, 0.2, 0.1], [True, True, False, False]) == 1.0
    assert auroc([0.1, 0.2, 0.8, 0.9], [True, True, False, False]) == 0.0
    assert auroc([0.5, 0.5], [True, False]) == 0.5
    assert auroc([0.9, 0.3, 0.6], [True, False, False]) == 1.0
    assert auroc([0.9, 0.6, 0.6], [True, True, False]) == 0.75
    assert auroc([0.9], [True]) is None


def test_error_signals():
    rows = [(True, False, 0.95), (True, False, 0.85), (False, True, 0.95), (False, True, 0.7), (True, True, 0.92)]
    sig = error_signals(rows)
    assert sig["split"] == {"n": 3, "errors": 2, "rate": pytest.approx(2 / 3)}
    assert sig["unanimous"] == {"n": 2, "errors": 0, "rate": 0.0}
    assert sig["confidence"][">=0.9"]["n"] == 3 and sig["confidence"]["<0.8"]["errors"] == 1
    # correct .95 .85 .92 vs wrong .95 .7: wins 0.5+1, 0+1, 0+1 = 3.5 of 6 pairs
    assert sig["confidence_auroc"] == pytest.approx(3.5 / 6)
