"""review_labels.py: queue order and a scripted session against a temp
store. No DB (texts are injected) and no writes to evals/labels."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import review_labels as rl  # noqa: E402
from _labels import (  # noqa: E402
    ANNOTATIONS_PATH,
    REVIEW_BUCKETS,
    load_annotations,
    make_annotation,
    make_set,
    resolve_set,
    review_queue,
    rubric_sections,
    save_set,
)

from aisafety_pipeline.taxonomy import TAXONOMY  # noqa: E402


def aid(n: int) -> str:
    return f"https://arxiv.org/abs/2601.{n:05d}"


def judge(paper, value, *, borderline=False, rationale="judge says so", run="judge-run-1",
          ts="2026-12-10T00:00:00Z", task="relevant"):
    return make_annotation(paper, task, value, kind="llm", labeller_id="claude-opus-5-5", run_id=run,
                           prompt_sha="p1", rubric_sha="r1", rationale=rationale, borderline=borderline, ts=ts)


def human(paper, value, who="alice", task="relevant"):
    return make_annotation(paper, task, value, kind="human", labeller_id=who, run_id=f"s-{who}")


# --- queue order -----------------------------------------------------------------


def test_queue_buckets_in_order_first_bucket_only():
    contested, split, border, rand1, rand2, done, split_and_contested, split_and_border = (aid(i) for i in range(1, 9))
    anns = [
        judge(contested, True), judge(contested, False),
        judge(split, True), judge(split, True),
        judge(border, True, borderline=True), judge(border, True),
        judge(rand1, False), judge(rand1, False),
        judge(done, True, borderline=True), human(done, False),
        judge(split_and_contested, True), judge(split_and_contested, False),
        judge(split_and_border, True, borderline=True),
    ]
    aids = [rand1, rand2, done, border, split, contested, split_and_contested, split_and_border]
    q = review_queue(aids, anns, "alice", split_aids={split, split_and_contested, split_and_border}, seed=0)
    buckets = dict(q)
    assert done not in buckets  # alice already judged it
    assert [b for _, b in q] == sorted((b for _, b in q), key=REVIEW_BUCKETS.index)
    assert buckets[contested] == buckets[split_and_contested] == "contested"
    assert buckets[split] == buckets[split_and_border] == "classifier-split"
    assert buckets[border] == "judge-borderline"
    assert buckets[rand1] == buckets[rand2] == "random"  # rand2 has no labels at all
    # Another labeller still gets `done`, and in its borderline bucket.
    assert dict(review_queue(aids, anns, "bob", split_aids=set()))[done] == "judge-borderline"


def test_queue_is_deterministic_and_input_order_free():
    anns = [judge(aid(i), True, borderline=i % 2 == 0) for i in range(1, 21)]
    aids = [aid(i) for i in range(1, 21)]
    q1 = review_queue(aids, anns, "alice", seed=3)
    assert q1 == review_queue(list(reversed(aids)), anns, "alice", seed=3)
    assert [a for a, _ in q1] != [a for a, _ in review_queue(aids, anns, "alice", seed=4)]


def test_human_tie_is_contested_and_only_newest_judge_version_flags_borderline():
    tie, old_flag = aid(1), aid(2)
    anns = [human(tie, True, "a"), human(tie, False, "b"),
            judge(old_flag, True, borderline=True, ts="2026-12-01T00:00:00Z"),
            make_annotation(old_flag, "relevant", True, kind="llm", labeller_id="claude-opus-5-5", run_id="r2",
                            prompt_sha="p1", rubric_sha="r2", ts="2026-12-10T00:00:00Z")]
    assert dict(review_queue([tie, old_flag], anns, "alice")) == {tie: "contested", old_flag: "random"}


def test_default_sets_leave_out_the_canary():
    names = rl.default_set_names()
    assert "canary" not in names and "llm-v1" in names


# --- rubric excerpts -------------------------------------------------------------


def test_rubric_excerpt_comes_from_the_rubric():
    sections = rubric_sections()
    r = rl.Rubric.load()
    assert "main contribution" in sections[rl.RELEVANCE]
    assert "1.1" not in sections[rl.RELEVANCE]  # stops at the next heading
    assert "Watermarking and provenance" in r.grey_zones()
    for phrase in TAXONOMY:
        assert r.tag_definition(phrase), phrase


# --- scripted session --------------------------------------------------------------


P1, P2, P3 = aid(101), aid(102), aid(103)
JUDGE_TEXT = "JUDGE-RATIONALE-SENTINEL"


@pytest.fixture
def env(tmp_path):
    store = tmp_path / "annotations.jsonl"
    # P1 judge-borderline (second), P3 unlabelled (random, last).
    seed = [judge(P1, False, rationale=JUDGE_TEXT, borderline=True), judge(P1, False, rationale=JUDGE_TEXT),
            judge(P2, True, borderline=True), judge(P2, False)]  # P2 contested: first in the queue
    store.write_text("".join(json.dumps(a) + "\n" for a in seed), encoding="utf-8")
    set_path = save_set(make_set("t", description="d", sampling_frame="f", aids=[P1, P2, P3]), tmp_path / "t.json")
    texts = {P1: ("Paper one", "Abstract one."), P2: ("Paper two", "Abstract two."), P3: ("Paper three", "")}
    return store, set_path, texts


class Script:
    """Feeds answers in order and records what was printed before each."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.out: list[str] = []
        self.prompts: list[tuple[str, int]] = []  # (prompt, len(out) when asked)

    def input(self, prompt):
        self.prompts.append((prompt, len(self.out)))
        if not self.answers:
            raise EOFError
        return self.answers.pop(0)

    def print(self, s=""):
        self.out.append(s)

    @property
    def text(self):
        return "\n".join(self.out)


def run(env, answers, *extra):
    store, set_path, texts = env
    s = Script(answers)
    rc = rl.main(["--labeller", "alice", "--set", str(set_path), "--store", str(store), *extra],
                 input_fn=s.input, print_fn=s.print, fetch_texts=lambda db, aids: {a: texts[a] for a in aids})
    return rc, s


def test_scripted_session_appends_and_reveals_after_answering(env):
    store, set_path, _ = env
    before = store.read_bytes()
    # P2 (contested): skip. P1: relevant, borderline, tags 1 and 3, a note, next. P3: quit.
    rc, s = run(env, ["s", "y", "y", "1,3", "looks like alignment", "", "q"])
    assert rc == 0
    after = store.read_bytes()
    assert after.startswith(before)  # existing lines untouched
    new = [json.loads(line) for line in after[len(before):].decode().splitlines()]
    assert [(a["aid"], a["task"]) for a in new] == [(P1, "relevant"), (P1, "tags")]
    rel, tags = new
    assert rel["value"] is True and rel["borderline"] is True and rel["rationale"] == "looks like alignment"
    assert rel["labeller"]["kind"] == "human" and rel["labeller"]["id"] == "alice"
    assert rel["labeller"]["rubric_sha"] == rl.Rubric.load().sha and rel["labeller"]["prompt_sha"] is None
    assert [p for p, v in tags["value"].items() if v] == [TAXONOMY[0], TAXONOMY[2]]
    assert set(tags["value"]) == set(TAXONOMY)
    load_annotations(store)  # the store still validates

    # The judge's rationale appears only after the last question about P1.
    note_prompt_at = next(at for p, at in s.prompts if p.strip().startswith("Note"))
    assert JUDGE_TEXT not in "\n".join(s.out[:note_prompt_at])
    assert JUDGE_TEXT in s.text and "you differ from the judge" in s.text
    assert "1 paper(s) labelled, 2 annotation(s)" in s.text


def test_quit_mid_paper_keeps_earlier_answers_and_reruns_skip_them(env):
    store, _, _ = env
    # P2: not relevant, not borderline, no note, next. P1: EOF mid-question.
    run(env, ["n", "", "", "", "y"])
    mine = [a for a in load_annotations(store) if a["labeller"]["kind"] == "human"]
    assert [(a["aid"], a["value"]) for a in mine] == [(P2, False)]
    _, s = run(env, ["q"])
    assert "2 papers for 'alice'" in s.text  # P2 is no longer offered


def test_quit_at_note_saves_the_paper_first(env):
    store, _, _ = env
    for quit_answers in (["y", "y", "2", "q"], ["n", ""]):  # q at the note; EOF at the note
        run(env, quit_answers)
    mine = [a for a in load_annotations(store) if a["labeller"]["kind"] == "human"]
    # First run labels P2 (relevant + tags, no note) and stops; the second labels P1 (not relevant).
    assert [(a["aid"], a["task"], a["rationale"]) for a in mine] == [(P2, "relevant", ""), (P2, "tags", ""),
                                                                    (P1, "relevant", "")]


def test_bucket_is_shown_only_with_the_reveal(env):
    _, s = run(env, ["n", "", "", "", "q"])
    first_answer_at = s.prompts[0][1]
    assert "contested" not in "\n".join(s.out[:first_answer_at])
    assert "queue: contested" in s.text


def test_change_answer_appends_a_newer_judgment(env):
    store, _, _ = env
    # P2: yes, not borderline, skip tags, no note; then change to no.
    run(env, ["y", "", "", "", "c", "n", "", "second thoughts", "", "q"])
    mine = [a for a in load_annotations(store) if a["labeller"]["kind"] == "human"]
    assert [a["value"] for a in mine] == [True, False]
    assert mine[1]["rationale"] == f"{rl.REVISED_NOTE} second thoughts"
    rs = resolve_set([P2], load_annotations(store), "relevant")
    assert (rs.gold[P2].value, rs.gold[P2].source) == (False, "human")


def test_human_label_overrides_judge_under_prefer_human(env):
    store, _, _ = env
    assert resolve_set([P1], load_annotations(store), "relevant").gold[P1].value is False  # judge
    run(env, ["s", "y", "", "0", "", "", "q"])
    anns = load_annotations(store)
    g = resolve_set([P1], anns, "relevant").gold[P1]
    assert (g.value, g.source) == (True, "human")
    assert resolve_set([P1], anns, "relevant", "llm-only").gold[P1].value is False


def test_limit_and_bad_handle(env):
    _, s = run(env, ["q"], "--limit", "1")
    assert "1 papers for 'alice'" in s.text
    with pytest.raises(SystemExit):
        run(env, [], "--labeller", "bad handle")
    with pytest.raises(SystemExit):
        run(env, [], "--limit", "0")


def test_tests_never_touch_the_real_store(env):
    store, _, _ = env
    assert store.resolve() != ANNOTATIONS_PATH.resolve()


# --- CSV export / import -----------------------------------------------------------


def csv_run(env, *extra):
    return run(env, [], *extra)


def fill(path: Path, answers: dict[str, dict[str, str]]) -> None:
    """Fill a CSV's answer columns the way an expert would, in a copy."""
    import csv

    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fields, rows = reader.fieldnames, list(reader)
    for r in rows:
        r.update(answers.get(r["aid"], {}))
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def human_lines(store):
    return [a for a in load_annotations(store) if a["labeller"]["kind"] == "human"]


def test_export_is_blind_and_complete(env, tmp_path):
    out = tmp_path / "bob.csv"
    rc, s = csv_run(env, "--export-csv", str(out))
    assert rc == 0
    text = out.read_text(encoding="utf-8-sig")
    assert out.read_bytes().startswith(b"\xef\xbb\xbf")  # BOM, for Excel
    assert JUDGE_TEXT not in text and "judge says so" not in text
    assert "contested" not in text and "bucket" not in text  # no hint of what the judge did
    import csv
    rows = list(csv.DictReader(out.open(encoding="utf-8-sig")))
    assert [r["aid"] for r in rows] == [P2, P1, P3]  # queue order
    assert rows[0]["abstract"] == "Abstract two."
    assert all(r["relevant"] == r["tags"] == "" for r in rows)
    instr = (tmp_path / "bob.instructions.md").read_text(encoding="utf-8")
    assert "Grey-zone rulings" in instr and f"1. **{TAXONOMY[0]}**" in instr and JUDGE_TEXT not in instr


def test_csv_round_trip_and_idempotent_import(env, tmp_path):
    store, _, _ = env
    out = tmp_path / "bob.csv"
    csv_run(env, "--export-csv", str(out))
    fill(out, {P1: {"relevant": "y", "borderline": "y", "tags": f"2; {TAXONOMY[3].upper()}", "notes": "a note"},
               P2: {"relevant": "N"}})  # P3 left blank: not reviewed
    rc, s = csv_run(env, "--import-csv", str(out))
    assert rc == 0, s.text
    mine = human_lines(store)
    assert [(a["aid"], a["task"]) for a in mine] == [(P2, "relevant"), (P1, "relevant"), (P1, "tags")]  # row order
    p2, rel, tags = mine
    assert (rel["value"], rel["borderline"], rel["rationale"]) == (True, True, "a note")
    assert [p for p, v in tags["value"].items() if v] == [TAXONOMY[1], TAXONOMY[3]]
    assert (p2["value"], p2["borderline"]) == (False, False)
    assert rel["labeller"]["run_id"].startswith("csv-alice-") and rel["labeller"]["rubric_sha"] == rl.Rubric.load().sha

    # Re-importing the same file writes nothing.
    before = store.read_bytes()
    rc, s = csv_run(env, "--import-csv", str(out))
    assert rc == 0 and store.read_bytes() == before and "3 unchanged" in s.text

    # A changed answer is appended as a newer judgment; the latest wins.
    fill(out, {P2: {"relevant": "y", "tags": "none"}})
    csv_run(env, "--import-csv", str(out))
    g = resolve_set([P2], load_annotations(store), "relevant").gold[P2]
    assert (g.value, g.source) == (True, "human")
    assert len(human_lines(store)) == 5  # + P2 relevant, + P2 tags (all false)

    # A fresh export leaves out what alice has now labelled.
    again = tmp_path / "again.csv"
    csv_run(env, "--export-csv", str(again))
    import csv
    assert [r["aid"] for r in csv.DictReader(again.open(encoding="utf-8-sig"))] == [P3]


@pytest.mark.parametrize("answers, message", [
    ({aid(999): {"relevant": "y"}}, "not in the given set"),
    ({P1: {"relevant": "y", "tags": f"{TAXONOMY[0]}; made-up tag"}}, "unknown tag 'made-up tag'"),
    ({P1: {"relevant": "y", "tags": "12"}}, "unknown tag '12'"),
    ({P1: {"relevant": "maybe"}}, "relevant must be y or n"),
    ({P1: {"relevant": "n", "tags": "1"}}, "tags given for a paper marked not relevant"),
    ({P1: {"borderline": "y"}}, "'relevant' is blank"),
    ({P1: {"relevant": "y", "rubric_sha": "8.61E+11"}}, "not a 12-character hex rubric version"),
])
def test_import_rejects_bad_files_and_writes_nothing(env, tmp_path, answers, message):
    store, _, _ = env
    out = tmp_path / "bad.csv"
    csv_run(env, "--export-csv", str(out))
    if aid(999) in answers:  # an aid the export didn't contain
        with out.open("a", encoding="utf-8") as f:
            f.write(f"{aid(999)},t,a,,y,,,\n")
    fill(out, {P2: {"relevant": "y"}, **answers})  # one good row too
    before = store.read_bytes()
    rc, s = csv_run(env, "--import-csv", str(out))
    assert rc == 1 and message in s.text
    assert store.read_bytes() == before


def test_import_skips_empty_rows_and_rejects_non_utf8(env, tmp_path):
    store, _, _ = env
    out = tmp_path / "x.csv"
    out.write_text(f"aid,relevant,borderline,tags,notes\n{P1},y,,,\n,,,,\n", encoding="utf-8")
    rc, s = csv_run(env, "--import-csv", str(out))
    assert rc == 0 and [a["aid"] for a in human_lines(store)] == [P1]
    out.write_bytes(f"aid,relevant,borderline,tags,notes\n{P2},y,,,caf\xe9\n".encode("cp1252"))
    rc, s = csv_run(env, "--import-csv", str(out))
    assert rc == 1 and "not UTF-8" in s.text and [a["aid"] for a in human_lines(store)] == [P1]


def test_import_rejects_duplicate_rows(env, tmp_path):
    store, _, _ = env
    out = tmp_path / "dup.csv"
    out.write_text(f"aid,relevant,borderline,tags,notes\n{P1},y,,,\n{P1},n,,,\n", encoding="utf-8")
    rc, s = csv_run(env, "--import-csv", str(out))
    assert rc == 1 and "more than once" in s.text and not human_lines(store)
