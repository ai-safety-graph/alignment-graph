from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from _labels import (  # noqa: E402
    ANNOTATIONS_PATH,
    LEGACY_LABELLER_ID,
    LabelStoreError,
    add_to_set,
    append_annotations,
    gold_fields,
    human_labelled,
    index_annotations,
    load_annotations,
    load_set,
    make_annotation,
    make_set,
    resolve_gold,
    resolve_set,
    save_set,
    set_path,
)
from migrate_eval_sets import migrate  # noqa: E402

A = "https://arxiv.org/abs/2401.00001"
B = "https://arxiv.org/abs/2401.00002"


def llm(value, task="relevant", *, aid=A, run="r1", rubric="rub1", ts="2026-12-08T00:00:00Z", legacy=False,
        labeller_id="claude-opus-5-5"):
    return make_annotation(aid, task, value, kind="llm", labeller_id=labeller_id, run_id=run,
                           rubric_sha=rubric, ts=ts, legacy=legacy)


def human(value, task="relevant", *, aid=A, who="alice", ts="2026-12-08T00:00:00Z"):
    return make_annotation(aid, task, value, kind="human", labeller_id=who, run_id=f"session-{who}", ts=ts)


def legacy(value, task="relevant", *, aid=A):
    return llm(value, task, aid=aid, run="legacy-x", rubric=None, legacy=True, labeller_id=LEGACY_LABELLER_ID)


class TestValidation:
    def test_rejects_non_canonical_aid(self):
        with pytest.raises(LabelStoreError, match="aid"):
            make_annotation("2401.00001", "relevant", True, kind="llm", labeller_id="m", run_id="r")

    def test_rejects_wrong_value_type_for_task(self):
        with pytest.raises(LabelStoreError, match="relevant"):
            make_annotation(A, "relevant", "yes", kind="llm", labeller_id="m", run_id="r")
        with pytest.raises(LabelStoreError, match="tags"):
            make_annotation(A, "tags", ["x"], kind="llm", labeller_id="m", run_id="r")

    def test_rejects_unknown_labeller_kind(self):
        with pytest.raises(LabelStoreError, match="kind"):
            make_annotation(A, "relevant", True, kind="robot", labeller_id="m", run_id="r")


class TestStoreIO:
    def test_append_then_load_round_trips(self, tmp_path):
        path = tmp_path / "labels" / "a.jsonl"
        records = [llm(True), human(False, aid=B)]
        append_annotations(records[:1], path)
        append_annotations(records[1:], path)
        assert load_annotations(path) == records

    def test_missing_store_is_empty(self, tmp_path):
        assert load_annotations(tmp_path / "nope.jsonl") == []

    def test_malformed_line_names_its_line_number(self, tmp_path):
        path = tmp_path / "a.jsonl"
        path.write_text(json.dumps(llm(True)) + "\n{not json\n")
        with pytest.raises(LabelStoreError, match=":2:"):
            load_annotations(path)


class TestResolveRelevant:
    def test_no_annotations_is_none(self):
        assert resolve_gold([], A, "relevant") is None

    def test_single_llm(self):
        g = resolve_gold([llm(True)], A, "relevant")
        assert (g.value, g.source, g.n_annotations) == (True, "llm-single", 1)

    def test_agreeing_llm_samples_are_consensus(self):
        g = resolve_gold([llm(True), llm(True)], A, "relevant")
        assert (g.value, g.source) == (True, "llm-consensus")

    def test_disagreeing_llm_samples_are_contested(self):
        g = resolve_gold([llm(True), llm(False)], A, "relevant")
        assert g.contested and g.value is None

    def test_human_overrides_llm_under_prefer_human(self):
        g = resolve_gold([llm(True), llm(True), human(False)], A, "relevant")
        assert (g.value, g.source) == (False, "human")

    def test_llm_only_ignores_humans(self):
        g = resolve_gold([llm(True), human(False)], A, "relevant", "llm-only")
        assert (g.value, g.source) == (True, "llm-single")

    def test_human_only_without_humans_is_none(self):
        assert resolve_gold([llm(True)], A, "relevant", "human-only") is None

    def test_human_majority_and_tie(self):
        two_to_one = [human(True, who="a"), human(True, who="b"), human(False, who="c")]
        assert resolve_gold(two_to_one, A, "relevant").value is True
        tie = [human(True, who="a"), human(False, who="b")]
        assert resolve_gold(tie, A, "relevant").contested

    def test_humans_latest_judgment_replaces_earlier(self):
        changed = [human(True, ts="2026-12-01T00:00:00Z"), human(False, ts="2026-12-02T00:00:00Z")]
        g = resolve_gold(changed, A, "relevant")
        assert (g.value, g.n_annotations) == (False, 1)

    def test_legacy_used_only_when_nothing_recorded(self):
        assert resolve_gold([legacy(True)], A, "relevant").source == "legacy"
        # A recorded judge outranks legacy, and disagreeing with it isn't contested.
        g = resolve_gold([legacy(True), llm(False)], A, "relevant")
        assert (g.value, g.source) == (False, "llm-single")

    def test_rubric_filter_keeps_only_matching_llm_annotations(self):
        anns = [legacy(True), llm(False, rubric="old"), llm(True, rubric="new")]
        g = resolve_gold(anns, A, "relevant", rubric_sha="new")
        assert (g.value, g.source, g.n_annotations) == (True, "llm-single", 1)
        assert resolve_gold(anns, A, "relevant", rubric_sha="other") is None

    def test_unknown_policy_raises(self):
        with pytest.raises(LabelStoreError, match="policy"):
            resolve_gold([], A, "relevant", "majority-of-vibes")

    def test_accepts_prebuilt_index(self):
        anns = [llm(True), llm(False, aid=B)]
        index = index_annotations(anns)
        assert resolve_gold(index, B, "relevant").value is False


class TestResolveTags:
    def test_disagreeing_phrase_is_dropped_not_the_paper(self):
        anns = [llm({"x": True, "y": False}, "tags"), llm({"x": True, "y": True}, "tags")]
        g = resolve_gold(anns, A, "tags")
        assert g.value == {"x": True}
        assert g.contested_tags == ("y",)
        assert not g.contested

    def test_phrase_reviewed_by_only_one_sample_still_counts(self):
        anns = [llm({"x": True}, "tags"), llm({"x": True, "z": False}, "tags")]
        assert resolve_gold(anns, A, "tags").value == {"x": True, "z": False}


class TestResolveSet:
    def test_counts_and_header(self):
        anns = [legacy(True), llm(True, aid=B), llm(False, aid=B)]
        C = "https://arxiv.org/abs/2401.00003"
        rs = resolve_set([A, B, C], anns, "relevant")
        assert set(rs.gold) == {A}
        assert rs.contested == [B]
        assert rs.unlabeled == [C]
        assert rs.header() == "gold (relevant, prefer-human): 0 human, 1 legacy, 1 contested, 1 unlabeled"

    def test_fingerprint_tracks_resolved_gold_not_store_size(self):
        base = [legacy(True)]
        unrelated = base + [llm(False, aid=B)]
        assert resolve_set([A], base, "relevant").fingerprint() == resolve_set([A], unrelated, "relevant").fingerprint()
        flipped = [human(False)]
        assert resolve_set([A], base, "relevant").fingerprint() != resolve_set([A], flipped, "relevant").fingerprint()


class TestSets:
    def test_save_load_round_trip(self, tmp_path):
        s = make_set("t", description="d", sampling_frame="f", aids=[A, B], titles={A: "Title"})
        path = save_set(s, tmp_path / "t.json")
        assert load_set(str(path)) == s

    def test_rejects_duplicate_aids_and_stray_titles(self):
        with pytest.raises(LabelStoreError, match="more than once"):
            make_set("t", description="d", sampling_frame="f", aids=[A, A])
        with pytest.raises(LabelStoreError, match="titles"):
            make_set("t", description="d", sampling_frame="f", aids=[A], titles={B: "x"})

    def test_set_path_maps_names_into_evals_sets(self):
        assert set_path("llm-v1").parts[-2:] == ("sets", "llm-v1.json")
        assert set_path("some/dir/x.json") == Path("some/dir/x.json")


class TestLegacyMigration:
    LEGACY = {
        A: {"labeled_by": "claude", "relevant": True, "title": "PrivÃ©e", "tags": {"x": True, "y": False}},
        B: {"labeled_by": "claude", "relevant": False, "title": "Other", "tags": {}},
    }

    def test_round_trip_resolves_to_the_legacy_labels(self):
        s, anns = migrate("t-v1", self.LEGACY, description="d", sampling_frame="f", created="2026-09-21T00:00:00Z")
        assert s["aids"] == [A, B]
        assert s["titles"][A] == "Privée"  # mojibake repaired
        assert all(a["legacy"] and a["labeller"]["id"] == LEGACY_LABELLER_ID for a in anns)
        assert all(a["labeller"]["prompt_sha"] is None for a in anns)

        for aid, entry in self.LEGACY.items():
            g = resolve_gold(anns, aid, "relevant")
            assert (g.value, g.source) == (entry["relevant"], "legacy")
        assert resolve_gold(anns, A, "tags").value == {"x": True, "y": False}
        assert resolve_gold(anns, B, "tags") is None  # tags weren't reviewed for a non-relevant paper


class TestCommittedStore:
    """The committed store itself must stay loadable and consistent."""

    def test_store_loads_and_every_set_resolves(self):
        anns = load_annotations(ANNOTATIONS_PATH)
        assert anns, "evals/labels/annotations.jsonl is missing or empty"
        sets_dir = ANNOTATIONS_PATH.parent.parent / "sets"
        for path in sorted(sets_dir.glob("*.json")):
            s = load_set(str(path))
            rs = resolve_set(s["aids"], anns, "relevant")
            assert not rs.unlabeled, f"{path.name}: papers without a relevance label: {rs.unlabeled[:3]}"

    def test_legacy_sets_have_the_migrated_counts(self):
        assert len(load_set("llm-v1")["aids"]) == 50
        assert len(load_set("relevance-v1")["aids"]) == 30


class TestBuilderHelpers:
    def test_add_to_set_creates_then_appends_once(self, tmp_path):
        path = tmp_path / "h-v1.json"
        add_to_set(str(path), A, "Title A", description="d", sampling_frame="f", stratum="s1")
        add_to_set(str(path), B, "Title B", description="ignored", sampling_frame="ignored")
        add_to_set(str(path), A, "Title A again", description="d", sampling_frame="f")
        s = load_set(str(path))
        assert s["name"] == "h-v1" and s["description"] == "d"
        assert s["aids"] == [A, B]
        assert s["titles"] == {A: "Title A", B: "Title B"}
        assert s["strata"] == {A: "s1"}

    def test_human_labelled_is_per_labeller_and_task(self):
        anns = [human(True, who="alice"), human(True, aid=B, who="bob"), llm(True, aid=B),
                human({"x": True}, "tags", aid=B, who="alice")]
        assert human_labelled(anns, "alice", "relevant") == {A}
        assert human_labelled(anns, "alice", "tags") == {B}


def test_gold_fields_rejects_mixed_policies():
    anns = [llm(True)]
    with pytest.raises(LabelStoreError, match="policies"):
        gold_fields([resolve_set([A], anns, "relevant"), resolve_set([A], anns, "tags", "llm-only")])
