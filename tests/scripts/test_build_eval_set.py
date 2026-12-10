from __future__ import annotations

import json
import random
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import build_eval_set as b  # noqa: E402
from _sampling import hash_sample, stratified_sample, uniform_sample  # noqa: E402

A = "https://arxiv.org/abs/"


def _aids(n: int) -> list[str]:
    return [f"{A}2601.{i:05d}" for i in range(n)]


# --- hash_sample ---------------------------------------------------------------


def test_hash_sample_is_deterministic_and_order_free():
    frame = _aids(500)
    first = hash_sample(frame, 50, seed=42)
    assert first == hash_sample(list(reversed(frame)), 50, seed=42)
    assert len(first) == 50 and len(set(first)) == 50


def test_hash_sample_seed_changes_the_draw():
    frame = _aids(500)
    assert hash_sample(frame, 50, seed=42) != hash_sample(frame, 50, seed=43)


def test_hash_sample_stable_as_frame_grows():
    frame = _aids(500)
    before = hash_sample(frame, 50, seed=42)
    after = hash_sample(frame + [f"{A}2612.{i:05d}" for i in range(20)], 50, seed=42)
    # New papers can only displace old ones; every old paper kept stays in order.
    kept = [aid for aid in after if aid in before]
    assert kept == before[: len(kept)]
    assert len(kept) >= 50 - 20


def test_hash_sample_small_frame():
    assert sorted(hash_sample(_aids(3), 10, seed=1)) == _aids(3)


# --- interactive-builder samplers ----------------------------------------------


def test_stratified_sample_round_robins_strata():
    rows = [{"id": i, "ai_regex_hit": 1, "ai_stage2_keep": True} for i in range(20)]
    rows += [{"id": 100 + i, "ai_regex_hit": 0, "ai_stage2_keep": False} for i in range(3)]
    out = stratified_sample(rows, 6, random.Random(0))
    assert len(out) == 6
    assert sum(r["id"] >= 100 for r in out) == 3


def test_stratified_sample_seeded():
    rows = [{"id": i, "ai_regex_hit": i % 2, "ai_stage2_keep": i % 3 == 0} for i in range(40)]
    assert stratified_sample(rows, 10, random.Random(7)) == stratified_sample(rows, 10, random.Random(7))


def test_uniform_sample_does_not_mutate_input():
    rows = list(range(10))
    out = uniform_sample(rows, 4, random.Random(0))
    assert rows == list(range(10)) and len(out) == 4 and set(out) <= set(rows)


# --- A/B helpers ---------------------------------------------------------------


def _rec(aid, group, old, new):
    return {"id": aid, "group": group, "old": old if isinstance(old, dict) else {"relevant": old},
            "new": new if isinstance(new, dict) else {"relevant": new}}


AB = [
    _rec(f"{A}1", "sample", True, True),
    _rec(f"{A}2", "sample", True, False),
    _rec(f"{A}3", "sample", False, True),
    _rec(f"{A}4", "sample", {"error": "x"}, False),
    _rec(f"{A}5", "known", True, False),
]


def test_ab_sample_ids_keep_draw_order():
    assert b.ab_sample_ids(AB) == [f"{A}1", f"{A}2", f"{A}3", f"{A}4"]


def test_ab_flips_skip_errors_and_other_groups():
    assert b.ab_flips(AB) == [f"{A}2", f"{A}3"]
    assert b.ab_flips(AB, group="known") == [f"{A}5"]


def test_load_ab_round_trip(tmp_path):
    p = tmp_path / "ab.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in AB) + "\n")
    assert b.load_ab(p) == AB


# --- borderline strata ---------------------------------------------------------


def test_borderline_strata_joins_groups_in_fixed_order():
    aids, strata = b.borderline_strata({
        "untagged": [f"{A}9", f"{A}2"],
        "ab-flip": [f"{A}2", f"{A}3"],
        "contradiction": [f"{A}3"],
        "deployment-ruling": [f"{A}7"],
    })
    assert aids == [f"{A}2", f"{A}3", f"{A}9", f"{A}7"]
    assert strata == {f"{A}2": "ab-flip+untagged", f"{A}3": "ab-flip+contradiction",
                      f"{A}9": "untagged", f"{A}7": "deployment-ruling"}


def test_borderline_strata_rejects_unknown_group():
    with pytest.raises(ValueError):
        b.borderline_strata({"vibes": [f"{A}1"]})


# --- whole-set determinism, with a fake DB --------------------------------------


class _FakeConn:
    """Answers the builder's queries from in-memory rows."""

    def __init__(self, papers: list[dict]):
        self.papers = papers

    def execute(self, sql, params=()):
        sql = " ".join(sql.split())
        if sql.startswith("SET "):
            return self
        if "id = ANY" in sql:
            rows = [{"id": p["id"], "title": p["title"]} for p in self.papers if p["id"] in params[0]]
        elif "count(*)" in sql:
            rows = [{"n": sum(1 for p in self.papers if p["rel"])}]
        elif "llm_relevant = false" in sql:
            rows = [{"id": p["id"]} for p in self.papers if p["rel"] is False]
        else:  # untagged relevant
            rows = [{"id": p["id"]} for p in sorted(self.papers, key=lambda p: p["id"]) if p["rel"] and not p["tags"]]
        self._rows = rows
        return self

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0]


def _fake_db():
    papers = [{"id": aid, "title": f"Paper  {i}\n", "rel": False, "tags": []} for i, aid in enumerate(_aids(400))]
    papers += [{"id": r["id"], "title": f"AB {r['id']}", "rel": True, "tags": ["x"]} for r in AB]
    papers += [{"id": aid, "title": "Known", "rel": True, "tags": ["x"]}
               for aid in b.KNOWN_CONTRADICTIONS + b.EXTRA if aid not in {r["id"] for r in AB}]
    papers[0].update(rel=True, tags=[])  # one untagged relevant paper
    return _FakeConn(papers)


def test_sets_rebuild_byte_identical(tmp_path):
    ab = tmp_path / "ab.jsonl"
    ab.write_text("".join(json.dumps(r) + "\n" for r in AB))
    as_of = date(2026, 12, 10)

    def build():
        conn = _fake_db()
        return [b.render(s) for s in (
            b.build_random_relevant(conn, ab, as_of),
            b.build_random_rejected(conn, 150, 42, as_of),
            b.build_borderline(conn, ab, as_of),
        )]

    first = build()
    assert first == build()
    rel, rej, border = (json.loads(t) for t in first)
    assert rel["created"] == "2026-12-10T00:00:00Z"
    assert rel["aids"] == b.ab_sample_ids(AB) and set(rel["strata"].values()) == {"ab-sample"}
    assert len(rej["aids"]) == 150 and set(rej["strata"].values()) == {"llm-rejected"}
    assert rej["titles"][rej["aids"][0]].startswith("Paper ") and "\n" not in rej["titles"][rej["aids"][0]]
    assert border["strata"][f"{A}2"] == "ab-flip"
    assert border["strata"]["https://arxiv.org/abs/2604.16224"] == "deployment-ruling"
    assert border["strata"][_aids(1)[0]] == "untagged"

    conn = _fake_db()
    other = b.render(b.build_random_rejected(conn, 150, 43, as_of))
    assert other != first[1]


def test_missing_paper_is_an_error(tmp_path):
    with pytest.raises(b.LabelStoreError):
        b.fetch_titles(_FakeConn([]), [f"{A}1"])
