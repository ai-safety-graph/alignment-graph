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
    human_done_for_llm_set,
    human_labelled,
    index_annotations,
    load_annotations,
    load_set,
    make_annotation,
    make_set,
    resolve_gold,
    resolve_set,
    resolve_tag_set,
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
            # A new set (canary, Session C's sets) is committed before the
            # judge labels it; the legacy sets must stay fully labelled.
            if s["name"] in ("llm-v1", "relevance-v1"):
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


# --- regression tests for the #102/#103 review findings -----------------------


class TestValidationFixes:
    def test_non_object_line_names_its_line_number(self, tmp_path):
        path = tmp_path / "a.jsonl"
        path.write_text(json.dumps(llm(True)) + "\n[1]\n")
        with pytest.raises(LabelStoreError, match=r":2: an annotation must be a JSON object"):
            load_annotations(path)

    @pytest.mark.parametrize("bad", ["true", 1, False, None])
    def test_legacy_must_be_literal_true(self, bad):
        a = legacy(True)
        a["legacy"] = bad
        with pytest.raises(LabelStoreError, match="legacy"):
            from _labels import validate_annotation
            validate_annotation(a)

    @pytest.mark.parametrize("bad", ["yesterday", "2026-12-08T00:00:00", 20261208])
    def test_ts_must_be_iso_with_timezone(self, bad):
        with pytest.raises(LabelStoreError, match="ts"):
            make_annotation(A, "relevant", True, kind="llm", labeller_id="m", run_id="r", ts=bad)

    def test_humans_latest_judgment_compares_times_not_text(self):
        # As text, "...:00.5Z" < "...:00Z"; as times it is half a second later.
        anns = [human(True, ts="2026-12-08T12:00:00Z"), human(False, ts="2026-12-08T12:00:00.5Z")]
        assert resolve_gold(anns, A, "relevant").value is False
        mixed = [human(True, ts="2026-12-08T12:00:00+00:00"), human(False, ts="2026-12-08T13:00:00+01:00"),
                 human(True, ts="2026-12-08T12:30:00Z")]
        assert resolve_gold(mixed, A, "relevant").value is True  # 12:30Z is the latest


class TestTagsFollowRelevance:
    TAGS = {"x": True, "y": False}

    def tags_for(self, anns, aids=(A,), policy="prefer-human"):
        rel = resolve_set(list(aids), anns, "relevant", policy)
        return resolve_tag_set(rel, anns)

    def test_human_not_relevant_overrides_legacy_tags(self):
        # The #103 high finding: legacy tags must not be scored once a human says not relevant.
        anns = [legacy(True), legacy(self.TAGS, "tags"), human(False)]
        ts = self.tags_for(anns)
        assert ts.gold == {} and ts.not_relevant == [A]

    def test_judge_not_relevant_overrides_legacy_tags(self):
        anns = [legacy(True), legacy(self.TAGS, "tags"), llm(False)]
        assert self.tags_for(anns).not_relevant == [A]

    def test_tags_come_from_the_relevance_tier(self):
        anns = [legacy(True), legacy(self.TAGS, "tags"), human(True), human({"x": False}, "tags")]
        g = self.tags_for(anns).gold[A]
        assert (g.value, g.source) == ({"x": False}, "human")

    def test_human_relevant_without_human_tags_is_unlabeled_not_legacy(self):
        anns = [legacy(True), legacy(self.TAGS, "tags"), human(True)]
        ts = self.tags_for(anns)
        assert ts.gold == {} and ts.unlabeled == [A]

    def test_recorded_judge_tags_do_not_mix_with_legacy(self):
        anns = [legacy(True), legacy(self.TAGS, "tags"), llm(True), llm({"y": True}, "tags")]
        g = self.tags_for(anns).gold[A]
        assert (g.value, g.source) == ({"y": True}, "llm-single")

    def test_legacy_only_behaves_as_before(self):
        anns = [legacy(True), legacy(self.TAGS, "tags")]
        g = self.tags_for(anns).gold[A]
        assert (g.value, g.source) == (self.TAGS, "legacy")

    def test_llm_only_policy_ignores_human_tags(self):
        anns = [llm(True), llm({"x": True}, "tags"), human(False), human({"x": False}, "tags")]
        g = self.tags_for(anns, policy="llm-only").gold[A]
        assert g.value == {"x": True}

    def test_contested_or_unlabeled_relevance_leaves_paper_out(self):
        anns = [llm(True), llm(False), llm(self.TAGS, "tags")]
        ts = self.tags_for(anns, aids=(A, B))
        assert ts.gold == {} and ts.unlabeled == [] and ts.not_relevant == []

    def test_header_counts_not_relevant(self):
        anns = [legacy(True), legacy(self.TAGS, "tags"), legacy(False, aid=B)]
        ts = self.tags_for(anns, aids=(A, B))
        assert ts.header() == "gold (tags, prefer-human): 0 human, 1 legacy, 0 contested, 1 not-relevant"

    def test_needs_a_relevance_set(self):
        with pytest.raises(LabelStoreError):
            resolve_tag_set(resolve_set([A], [], "tags"), [])

    def test_unknown_tier_raises(self):
        with pytest.raises(LabelStoreError, match="tier"):
            resolve_gold([], A, "tags", tier="robot")


class TestStaleHumanTags:
    def test_tags_of_a_human_who_changed_to_not_relevant_are_dropped(self):
        def h(v, task, who, day):
            return human(v, task, who=who, ts=f"2026-12-0{day}T00:00:00Z")
        anns = [h(True, "relevant", "alice", 1), h({"x": True}, "tags", "alice", 1),
                h(False, "relevant", "alice", 2),
                h(True, "relevant", "bob", 1), h({"x": False}, "tags", "bob", 1),
                h(True, "relevant", "carol", 1), h({"x": True}, "tags", "carol", 1)]
        rel = resolve_set([A], anns, "relevant")
        assert rel.gold[A].value is True  # bob and carol outvote alice
        g = resolve_tag_set(rel, anns).gold[A]
        # Without the fix alice's stale {x: True} makes it 2-1 for True.
        assert g.n_annotations == 2
        assert g.contested_tags == ("x",)  # bob vs carol: a genuine tie


class TestRestrict:
    def test_restricted_set_describes_only_the_scored_papers(self):
        anns = [legacy(True), legacy(False, aid=B)]
        full = resolve_set([A, B], anns, "relevant")
        part = full.restrict([A])
        assert set(part.gold) == {A}
        assert part.source_counts()["legacy"] == 1
        assert part.fingerprint() != full.fingerprint()
        assert part.fingerprint() == resolve_set([A], anns, "relevant").fingerprint()


class TestHumanDoneForLlmSet:
    def test_relevance_only_judgment_still_needs_tags(self):
        anns = [human(True, who="alice"),                                  # A: relevant, no tags yet
                human(False, aid=B, who="alice"),                          # B: not relevant, done
                human(True, aid="https://arxiv.org/abs/2401.00003", who="alice"),
                human({"x": True}, "tags", aid="https://arxiv.org/abs/2401.00003", who="alice")]
        assert human_done_for_llm_set(anns, "alice") == {B, "https://arxiv.org/abs/2401.00003"}

    def test_uses_latest_relevance_call(self):
        anns = [human(False, who="alice", ts="2026-12-01T00:00:00Z"), human(True, who="alice", ts="2026-12-02T00:00:00Z")]
        assert human_done_for_llm_set(anns, "alice") == set()

    def test_other_labellers_do_not_count(self):
        assert human_done_for_llm_set([human(False, who="bob")], "alice") == set()


# --- judge provenance in gold (Session B) ------------------------------------------


def test_gold_records_its_labellers_and_judge_note():
    anns = [llm(True, rubric="rubA"), llm(True, rubric="rubA", run="r2"),
            llm(True, aid=B, labeller_id="claude-unrecorded", rubric=None, legacy=True)]
    rs = resolve_set([A, B], anns, "relevant")
    assert rs.gold[A].labellers == (("claude-opus-5-5", "rubA"),)
    assert rs.judges() == [("claude-opus-5-5", "rubA"), ("claude-unrecorded", None)]
    note = rs.judge_note()
    assert note.startswith("agreement with judge claude-opus-5-5 under rubric rubA, claude-unrecorded")
    assert "not accuracy" in note
    assert gold_fields([rs])["gold_judges"] == {"relevant": [["claude-opus-5-5", "rubA"],
                                                             ["claude-unrecorded", None]]}


def test_judge_note_is_none_for_all_human_gold():
    h = make_annotation(A, "relevant", True, kind="human", labeller_id="savva", run_id="s1")
    rs = resolve_set([A], [h, llm(False)], "relevant")
    assert rs.judges() == [] and rs.judge_note() is None


def test_newest_judge_version_supersedes_older_ones():
    old = [llm(True, rubric="r1", ts="2026-12-09T00:00:00Z"), llm(False, rubric="r1", ts="2026-12-09T00:00:01Z")]
    assert resolve_gold(old, A, "relevant").contested
    new = [llm(True, rubric="r2", run="r2", ts="2026-12-10T00:00:00Z"),
           llm(True, rubric="r2", run="r2", ts="2026-12-10T00:00:01Z")]
    g = resolve_gold(old + new, A, "relevant")
    assert (g.value, g.source, g.n_annotations) == (True, "llm-consensus", 2)
    assert g.labellers == (("claude-opus-5-5", "r2"),)
    # An explicit rubric filter still picks the older version.
    assert resolve_gold(old + new, A, "relevant", rubric_sha="r1").contested


def test_newest_version_applies_to_tags_and_ignores_legacy():
    anns = [llm({"x": True}, "tags", rubric="r1", ts="2026-12-09T00:00:00Z"),
            llm({"x": False}, "tags", rubric="r2", ts="2026-12-10T00:00:00Z"),
            llm({"x": True}, "tags", labeller_id="claude-unrecorded", rubric=None, legacy=True,
                ts="2026-12-11T00:00:00Z")]
    g = resolve_gold(anns, A, "tags", tier="llm")
    assert g.value == {"x": False}


def test_equal_timestamps_go_to_the_version_appended_later():
    ts = "2026-12-10T00:00:00Z"
    anns = [llm(True, rubric="r1", ts=ts), llm(False, rubric="r2", run="r2", ts=ts)]
    assert resolve_gold(anns, A, "relevant").value is False
    assert resolve_gold(list(reversed(anns)), A, "relevant").value is True


def test_newest_not_relevant_never_pairs_with_older_tags():
    anns = [llm(True, rubric="r1", ts="2026-12-09T00:00:00Z"),
            llm({"x": True}, "tags", rubric="r1", ts="2026-12-09T00:00:00Z"),
            llm(False, rubric="r2", run="r2", ts="2026-12-10T00:00:00Z")]
    rel = resolve_set([A], anns, "relevant")
    tags = resolve_tag_set(rel, anns)
    assert rel.gold[A].value is False and tags.not_relevant == [A] and not tags.gold


def test_tier_aids_and_mixed_gold():
    hum = make_annotation(B, "relevant", False, kind="human", labeller_id="savva", run_id="s1")
    rs = resolve_set([A, B], [llm(True), llm(True), hum, llm(True, aid=B)], "relevant")
    assert rs.tier_aids() == {"human": [B], "llm": [A]} and rs.mixed
    assert rs.judge_note().endswith("on LLM gold; the 1 paper(s) with human gold are scored separately")
    assert not rs.restrict([A]).mixed and not rs.restrict([B]).mixed
    assert resolve_set([A, B], [llm(True), llm(True), hum, llm(True, aid=B)], "relevant", "llm-only").mixed is False
