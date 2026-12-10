"""Unit tests for the Claude judge (scripts/judge_labels.py). No network:
responses are fake message objects shaped like the Anthropic SDK's."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

import judge_labels as jl  # noqa: E402
from _labels import RUBRIC_PATH, load_annotations, make_annotation, resolve_gold  # noqa: E402

from aisafety_pipeline.taxonomy import TAXONOMY  # noqa: E402

A = "https://arxiv.org/abs/2401.00001"
B = "https://arxiv.org/abs/2401.00002"


def msg(payload=None, *, text=None, stop="end_turn", usage=None, category=None):
    if text is None:
        text = json.dumps(payload)
    content = [SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)]
    return SimpleNamespace(content=content, stop_reason=stop,
                           stop_details=SimpleNamespace(category=category) if stop == "refusal" else None,
                           usage=usage or SimpleNamespace(input_tokens=100, output_tokens=50,
                                                          cache_creation_input_tokens=0,
                                                          cache_read_input_tokens=0))


def good(relevant=True, tags=("large language model safety",), borderline=False):
    return {"rationale": "It studies jailbreaks.", "tags": list(tags), "relevant": relevant,
            "borderline": borderline}


# --- prompt and schema -----------------------------------------------------------


def test_schema_is_reason_first_and_closed():
    assert list(jl.JUDGE_SCHEMA["properties"]) == ["rationale", "tags", "relevant", "borderline"]
    assert jl.JUDGE_SCHEMA["required"] == ["rationale", "tags", "relevant", "borderline"]
    assert jl.JUDGE_SCHEMA["additionalProperties"] is False
    assert jl.JUDGE_SCHEMA["properties"]["tags"]["items"]["enum"] == list(TAXONOMY)


def test_system_inlines_the_rubric_and_is_cacheable():
    rubric = RUBRIC_PATH.read_text(encoding="utf-8")
    system = jl.build_system(rubric)
    assert len(system) == 1 and system[0]["cache_control"] == {"type": "ephemeral"}
    assert rubric.strip() in system[0]["text"]
    assert jl.build_system(rubric) == system  # byte-identical across calls


def test_params_are_blind_to_the_classifier():
    params = jl.build_params("T", "Abs", jl.build_system("R"))
    assert params["model"] == jl.JUDGE_MODEL
    assert params["output_config"]["effort"] == jl.JUDGE_EFFORT
    assert params["output_config"]["format"] == {"type": "json_schema", "schema": jl.JUDGE_SCHEMA}
    assert params["messages"] == [{"role": "user", "content": "Title: T\n\nAbstract: Abs"}]
    assert "temperature" not in params and "thinking" not in params


def test_prompt_sha_tracks_model_and_effort_but_not_rubric():
    sha = jl.judge_prompt_sha()
    assert len(sha) == 12
    assert jl.judge_prompt_sha() == sha
    assert jl.judge_prompt_sha(effort="high") != sha
    assert jl.judge_prompt_sha(model="claude-sonnet-5-5") != sha


# --- parsing ---------------------------------------------------------------------


def test_parse_ok_and_dedupes_tags():
    j = jl.parse_judgment(msg(good(tags=["large language model safety", "large language model safety"])))
    assert j == jl.Judgment("It studies jailbreaks.", ["large language model safety"], True, False)


@pytest.mark.parametrize("m, kind", [
    (msg(good(), stop="refusal", category="cyber"), "refusal"),
    (msg(good(), stop="max_tokens"), "max_tokens"),
    (msg(text="not json"), "parse"),
    (msg(["a list"]), "parse"),
    (msg({k: v for k, v in good().items() if k != "borderline"}), "parse"),
    (msg({**good(), "relevant": "yes"}), "parse"),
    (msg({**good(), "rationale": "  "}), "parse"),
    (msg({**good(), "tags": ["made-up tag"]}), "parse"),
])
def test_parse_failures(m, kind):
    with pytest.raises(jl.JudgeError) as exc:
        jl.parse_judgment(m)
    assert exc.value.kind == kind


def test_parse_no_text_block():
    m = SimpleNamespace(content=[SimpleNamespace(type="thinking", thinking="")], stop_reason="end_turn")
    with pytest.raises(jl.JudgeError, match="no text block"):
        jl.parse_judgment(m)


# --- annotations -----------------------------------------------------------------


def _anns(j):
    return jl.to_annotations(A, j, run_id="run1", model="claude-opus-5-5", prompt_sha="p" * 12,
                             rubric_sha_="r" * 12, ts="2026-12-09T00:00:00Z")


def test_relevant_sample_writes_relevance_and_full_tags():
    rel, tags = _anns(jl.Judgment("why", ["AI governance and policy"], True, True))
    assert rel["task"] == "relevant" and rel["value"] is True and rel["borderline"] is True
    assert rel["labeller"] == {"kind": "llm", "id": "claude-opus-5-5", "prompt_sha": "p" * 12,
                               "rubric_sha": "r" * 12, "run_id": "run1"}
    assert set(tags["value"]) == set(TAXONOMY)
    assert [p for p, v in tags["value"].items() if v] == ["AI governance and policy"]
    assert "legacy" not in rel


def test_not_relevant_sample_writes_no_tags():
    anns = _anns(jl.Judgment("no", ["AI governance and policy"], False, False))
    assert [a["task"] for a in anns] == ["relevant"]


def test_two_disagreeing_samples_resolve_contested():
    anns = _anns(jl.Judgment("a", [], True, False)) + _anns(jl.Judgment("b", [], False, True))
    assert resolve_gold(anns, A, "relevant").contested


# --- selection, cost, writing ----------------------------------------------------


def test_select_skips_same_version_only_and_dedupes():
    done = make_annotation(A, "relevant", True, kind="llm", labeller_id="m", run_id="r",
                           prompt_sha="p", rubric_sha="r1")
    todo, skipped = jl.select_aids([A, B, A], [done], model="m", prompt_sha="p", rubric_sha_="r1")
    assert (todo, skipped) == ([B], [A])
    todo, _ = jl.select_aids([A, B], [done], model="m", prompt_sha="p", rubric_sha_="r2")
    assert todo == [A, B]
    todo, _ = jl.select_aids([A, B], [done], model="m", prompt_sha="p", rubric_sha_="r1", force=True, limit=1)
    assert todo == [A]


def test_usage_cost():
    u = jl.Usage()
    u.add(SimpleNamespace(input_tokens=1_000_000, output_tokens=100_000, cache_creation_input_tokens=0,
                          cache_read_input_tokens=1_000_000))
    assert u.cost() == pytest.approx(4.0 + 2.0 + 0.2)
    assert u.cost(batch=True) == pytest.approx(3.1)


def test_estimate_scales_with_samples_and_caching():
    paper = [("T", "A" * 350)]
    one = jl.estimate_usage("x" * 3500, paper, samples=1, cached=False)
    two = jl.estimate_usage("x" * 3500, paper, samples=2, cached=False)
    assert two.output == 2 * one.output == 2 * jl.ASSUMED_OUTPUT_TOKENS
    assert two.input == pytest.approx(2 * one.input, abs=1)
    cached = jl.estimate_usage("x" * 3500, paper, samples=2, cached=True)
    assert (cached.cache_write, cached.cache_read) == (1000, 1000)
    assert cached.input == two.input - 2000
    assert cached.cost() < two.cost()


def test_complete_papers_drops_partial():
    j = jl.Judgment("r", [], True, False)
    ok, incomplete = jl.complete_papers({A: [j, j], B: [j, jl.JudgeError("api", "boom")]}, samples=2)
    assert list(ok) == [A] and incomplete == [B]


def test_write_run_appends_annotations_and_record(tmp_path):
    ann, runs = tmp_path / "a.jsonl", tmp_path / "runs.jsonl"
    j = jl.Judgment("r", ["AI governance and policy"], True, False)
    meta = {"model": "claude-opus-5-5", "effort": "medium", "prompt_sha": "p" * 12, "rubric_sha": "r" * 12,
            "sets": ["llm-v1"], "samples": 2}
    usage = jl.Usage(input=1000, output=500)
    rec = jl.write_run(run_id="run1", ok={A: [j, j]}, meta=meta, usage=usage, batch=False, errors=[],
                       incomplete=[B], annotations_path=ann, runs_path=runs)
    assert len(load_annotations(ann)) == 4
    assert rec["n_annotations"] == 4 and rec["incomplete"] == [B] and rec["mode"] == "direct"
    assert json.loads(runs.read_text())["cost_usd"] == pytest.approx(round(usage.cost(), 4))


def test_write_run_refuses_a_run_already_written(tmp_path):
    ann, runs = tmp_path / "a.jsonl", tmp_path / "runs.jsonl"
    j = jl.Judgment("r", [], False, False)
    kw = {"run_id": "run1", "ok": {A: [j, j]}, "usage": jl.Usage(), "batch": True, "errors": [], "incomplete": [],
          "meta": {"model": "m", "prompt_sha": "p", "rubric_sha": "r"}, "annotations_path": ann, "runs_path": runs}
    jl.write_run(**kw)
    with pytest.raises(SystemExit):
        jl.write_run(**kw)
    assert len(load_annotations(ann)) == 2


def test_pending_batches_are_skipped_until_collected(tmp_path):
    ann, runs, bdir = tmp_path / "a.jsonl", tmp_path / "runs.jsonl", tmp_path / "batches"
    bdir.mkdir()
    manifest = {"batch_id": "b1", "run_id": "run1", "samples": 2, "custom_ids": {"p0-s0": A, "p0-s1": A},
                "meta": {"model": "m", "prompt_sha": "p", "rubric_sha": "r"}}
    (bdir / "b1.json").write_text(json.dumps(manifest))
    kw = {"batch_dir": bdir, "annotations_path": ann, "runs_path": runs}
    assert jl.pending_batch_aids("m", "p", "r", **kw) == {A: "b1"}
    assert jl.pending_batch_aids("m", "p", "other", **kw) == {}
    j = jl.Judgment("r", [], True, False)
    jl.write_run(run_id="run1", ok={A: [j, j]}, meta=manifest["meta"], usage=jl.Usage(), batch=True, errors=[],
                 incomplete=[], annotations_path=ann, runs_path=runs)
    assert jl.pending_batch_aids("m", "p", "r", **kw) == {}


def test_prompt_sha_covers_the_user_message_template(monkeypatch):
    sha = jl.judge_prompt_sha()
    monkeypatch.setattr(jl, "build_user_message", lambda t, a: f"Paper: {t}\n{a}")
    assert jl.judge_prompt_sha() != sha


def test_write_run_stamps_annotations_with_the_run_start(tmp_path):
    ann, runs = tmp_path / "a.jsonl", tmp_path / "runs.jsonl"
    j = jl.Judgment("r", [], False, False)
    meta = {"model": "m", "prompt_sha": "p", "rubric_sha": "r", "started": "2026-12-01T00:00:00Z"}
    jl.write_run(run_id="run1", ok={A: [j, j]}, meta=meta, usage=jl.Usage(), batch=True, errors=[],
                 incomplete=[], annotations_path=ann, runs_path=runs)
    assert {a["ts"] for a in load_annotations(ann)} == {"2026-12-01T00:00:00Z"}
