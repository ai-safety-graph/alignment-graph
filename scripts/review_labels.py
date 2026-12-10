#!/usr/bin/env python3
"""
Blind human review of eval-set papers. For each paper you see the title,
the abstract and the rubric's definition of relevance, and you answer
first: relevant or not, borderline or not, and the tags if relevant. Your
answer is appended to the label store at once, as `"kind": "human"`
annotations under --labeller. Only then does the script show what the
Claude judge said, with its rationale.

The store is append-only: nothing here edits or deletes a line. Changing
your mind (`c` after the reveal) appends a newer judgment, and your latest
judgment is the one that counts. Since you have seen the judge by then,
a changed answer's note says so.

Queue order (papers you already judged for relevance are skipped):
  1. contested         the judge's two samples disagree, or humans are tied
  2. classifier-split  repeated classifier runs disagreed (review-split-v1)
  3. judge-borderline  the judge flagged the paper borderline
  4. random            everything else, in a fixed seeded order
By default the queue covers every set in evals/sets/ except the canary;
--set restricts it.

Quit any time with `q`, Ctrl-C or Ctrl-D: every paper you finished is
already on disk, and quitting at a paper's last prompt (the note) saves
that paper first. A paper's queue bucket says what the judge did, so it
is shown only with the reveal (the order is fixed, so its position
hints at it: answer from the paper). Commit evals/ afterwards. Reads
titles and abstracts from the DB (read-only); no API calls.

For experts who won't run the repo, --export-csv writes the same queue
(blind: no judge output and no buckets) as a CSV plus an instructions file, and
--import-csv validates a filled-in copy and appends it under --labeller
(see scripts/_labels_csv.py for the format). Import needs no DB, rejects
the whole file on any error, and is idempotent.

Usage:
    python scripts/review_labels.py --labeller alice
    python scripts/review_labels.py --labeller alice --set borderline-v1 --limit 20
    python scripts/review_labels.py --labeller bob --limit 50 --export-csv bob.csv
    python scripts/review_labels.py --labeller bob --import-csv bob.csv
"""
from __future__ import annotations

import argparse
import re
import sys
import textwrap
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent.parent / ".env", override=False)
except ImportError:
    pass

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from _labels import (  # noqa: E402
    ANNOTATIONS_PATH,
    NOT_REVIEWED_BY_DEFAULT,
    SETS_DIR,
    SPLIT_SET,
    append_annotations,
    index_annotations,
    latest_judge_annotations,
    load_annotations,
    load_set,
    make_annotation,
    now_ts,
    review_queue,
    rubric_sections,
    rubric_sha,
)
from _labels_csv import (  # noqa: E402
    CsvImportError,
    annotations_for,
    csv_run_id,
    export_csv,
    instructions_path,
    read_csv,
)

from aisafety_pipeline.taxonomy import TAXONOMY  # noqa: E402

BLUE = "\033[94m"; GREEN = "\033[92m"; YELLOW = "\033[93m"; DIM = "\033[2m"; RESET = "\033[0m"

RELEVANCE = "1. Relevance"
GENERAL_RULES = "1.1 General rules"
GREY_ZONES = "1.2 Grey-zone rulings"
BORDERLINE = "1.3 Borderline"
REVISED_NOTE = "[revised after seeing the judge]"


class Quit(Exception):
    """The reviewer asked to stop."""


# --- rubric excerpts -------------------------------------------------------------


@dataclass(frozen=True)
class Rubric:
    sha: str
    sections: dict[str, str]

    @classmethod
    def load(cls) -> Rubric:
        return cls(rubric_sha(), rubric_sections())

    def grey_zones(self) -> list[str]:
        """Topic names of the grey-zone table (`| **Topic** | ...`)."""
        return re.findall(r"^\|\s*\*\*(.+?)\*\*", self.sections.get(GREY_ZONES, ""), re.M)

    def excerpt(self) -> str:
        """What every paper is shown: the core definition, and the names of
        the grey zones that have rulings (`r` prints them in full)."""
        zones = ", ".join(self.grey_zones())
        return f"{self.sections[RELEVANCE]}\n\nGrey zones with rulings (`r` to read them): {zones}."

    def full_relevance(self) -> str:
        return "\n\n".join(f"## {h}\n{self.sections[h]}" for h in (RELEVANCE, GENERAL_RULES, GREY_ZONES, BORDERLINE)
                           if h in self.sections)

    def tag_definition(self, phrase: str) -> str:
        """A tag's definition up to its first full stop."""
        text = " ".join(self.sections.get(phrase, "").split())
        first = re.split(r"(?<=\.)\s", text, maxsplit=1)[0]
        return first


# --- one review session ----------------------------------------------------------


@dataclass
class Answer:
    relevant: bool
    borderline: bool
    tags: dict[str, bool] | None  # None: tags not reviewed
    note: str
    quit_after: bool = False  # the reviewer quit at the note prompt: save, then stop


@dataclass
class Session:
    labeller: str
    store: Path
    rubric: Rubric
    annotations: list[dict]
    input_fn: Callable[[str], str] = input
    print_fn: Callable[[str], None] = print
    run_id: str = ""
    written: int = 0
    papers: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.run_id = self.run_id or f"review-{self.labeller}-{now_ts()}"
        self.index = index_annotations(self.annotations)

    # -- prompts

    def ask(self, prompt: str, choices: dict[str, str]) -> str:
        """One keypress-style answer from `choices` (answer -> meaning)."""
        while True:
            ans = self.input_fn(prompt).strip().lower()
            if ans in choices:
                if choices[ans] == "quit":
                    raise Quit
                return choices[ans]
            self.print_fn(f"  please answer one of: {', '.join(k or 'Enter' for k in choices)}")

    def ask_tags(self) -> dict[str, bool] | None:
        self.print_fn("  Tags (only where the main contribution fits the definition):")
        for i, phrase in enumerate(TAXONOMY, 1):
            self.print_fn(f"    {i:2d}. {phrase}: {DIM}{self.rubric.tag_definition(phrase)}{RESET}")
        while True:
            ans = self.input_fn("  Tag numbers, comma-separated (0 = no tag fits, Enter = skip tags, q = quit): ").strip()
            if ans.lower() == "q":
                raise Quit
            if not ans:
                return None
            if ans == "0":
                return {p: False for p in TAXONOMY}
            try:
                picked = {int(x) for x in ans.replace(" ", "").split(",") if x}
            except ValueError:
                picked = {0}
            if picked and all(1 <= n <= len(TAXONOMY) for n in picked):
                return {p: (i in picked) for i, p in enumerate(TAXONOMY, 1)}
            self.print_fn(f"  please give numbers from 1 to {len(TAXONOMY)}, 0, or Enter")

    def ask_answer(self) -> Answer | None:
        """The reviewer's judgment, or None to skip the paper."""
        while True:
            rel = self.ask("  Relevant? [y]es [n]o [s]kip [r]ubric [q]uit: ",
                           {"y": "yes", "n": "no", "s": "skip", "r": "rubric", "q": "quit"})
            if rel == "rubric":
                self.print_fn(self.rubric.full_relevance())
                continue
            break
        if rel == "skip":
            return None
        borderline = self.ask("  Borderline (a careful reader could decide the other way)? [y/N]: ",
                              {"y": "yes", "n": "no", "": "no", "q": "quit"}) == "yes"
        tags = self.ask_tags() if rel == "yes" else None
        # Quitting at the last prompt keeps the paper's answers (with no
        # note) rather than throwing them away.
        try:
            note = self.input_fn("  Note (optional, Enter to skip, q = save and quit): ").strip()
        except (EOFError, KeyboardInterrupt):
            note = "q"
        if note.lower() == "q":
            return Answer(rel == "yes", borderline, tags, "", quit_after=True)
        return Answer(rel == "yes", borderline, tags, note)

    # -- writing

    def write(self, aid: str, ans: Answer) -> None:
        common = {"kind": "human", "labeller_id": self.labeller, "run_id": self.run_id,
                  "rubric_sha": self.rubric.sha, "rationale": ans.note, "borderline": ans.borderline}
        records = [make_annotation(aid, "relevant", ans.relevant, **common)]
        if ans.relevant and ans.tags is not None:
            records.append(make_annotation(aid, "tags", ans.tags, **common))
        append_annotations(records, self.store)
        self.written += len(records)
        if aid not in self.papers:
            self.papers.append(aid)

    # -- the reveal

    def reveal(self, aid: str, ans: Answer) -> None:
        judged = latest_judge_annotations(self.index.get((aid, "relevant"), []))
        if not judged:
            self.print_fn(f"  {DIM}no recorded judge label for this paper{RESET}")
            return
        verdicts = {a["value"] for a in judged}
        if verdicts == {ans.relevant}:
            summary = f"{GREEN}you agree with the judge{RESET}"
        elif len(verdicts) > 1:
            summary = f"{YELLOW}the judge's samples disagree{RESET}"
        else:
            summary = f"{YELLOW}you differ from the judge{RESET}"
        self.print_fn(f"  Judge ({judged[0]['labeller']['id']}): {summary}")
        tags = latest_judge_annotations(self.index.get((aid, "tags"), []))
        for i, a in enumerate(judged, 1):
            flag = ", borderline" if a["borderline"] else ""
            self.print_fn(f"    sample {i}: {'relevant' if a['value'] else 'not relevant'}{flag}")
            self.print_fn(textwrap.fill(a["rationale"], width=100, initial_indent="      ", subsequent_indent="      "))
        for i, t in enumerate(tags, 1):
            on = [p for p, v in t["value"].items() if v]
            self.print_fn(f"    tags {i}: {', '.join(on) or '(none)'}")

    # -- main loop

    def review(self, aid: str, bucket: str, pos: str, title: str, abstract: str) -> None:
        # The bucket says what the judge did (flagged borderline, samples
        # split), so it is shown only with the reveal.
        self.print_fn(f"{'-' * 78}\n{BLUE}[{pos}]{RESET}  {aid}\n")
        self.print_fn(textwrap.fill(title, width=100))
        self.print_fn("")
        self.print_fn(textwrap.fill(abstract or "(no abstract)", width=100))
        self.print_fn(f"\n{DIM}{self.rubric.excerpt()}{RESET}\n")
        ans = self.ask_answer()
        if ans is None:
            return
        self.write(aid, ans)
        if ans.quit_after:
            raise Quit
        while True:
            self.print_fn(f"  {DIM}queue: {bucket}{RESET}")
            self.reveal(aid, ans)
            nxt = self.ask("  [Enter] next, [c] change my answer, [q] quit: ", {"": "next", "c": "change", "q": "quit"})
            if nxt == "next":
                return
            revised = self.ask_answer()
            if revised is None:
                return
            revised.note = f"{REVISED_NOTE} {revised.note}".strip()
            self.write(aid, revised)
            if revised.quit_after:
                raise Quit
            ans = revised

    def run(self, queue: list[tuple[str, str]], texts: dict[str, tuple[str, str]]) -> None:
        for i, (aid, bucket) in enumerate(queue, 1):
            title, abstract = texts[aid]
            self.review(aid, bucket, f"{i}/{len(queue)}", title, abstract)


# --- queue and texts ---------------------------------------------------------------


def positive_int(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return n


def default_set_names() -> list[str]:
    return [p.stem for p in sorted(SETS_DIR.glob("*.json")) if p.stem not in NOT_REVIEWED_BY_DEFAULT]


def queue_for(set_names: list[str], annotations: list[dict], labeller: str, seed: int) -> list[tuple[str, str]]:
    aids = [aid for name in set_names for aid in load_set(name)["aids"]]
    split = set(load_set(SPLIT_SET)["aids"]) if (SETS_DIR / f"{SPLIT_SET}.json").exists() else set()
    return review_queue(aids, annotations, labeller, split_aids=split, seed=seed)


def instructions(rubric: Rubric, labeller: str) -> str:
    tags = "\n".join(f"{i}. **{p}**: {' '.join(rubric.sections.get(p, '').split())}"
                     for i, p in enumerate(TAXONOMY, 1))
    return f"""# Labelling instructions for {labeller}

Fill in the last four columns of the CSV, one row per paper, judging from the title and abstract only.
Rubric version {rubric.sha}.

- **relevant**: `y` or `n` under the rubric below. Leave the row's answers blank to skip a paper.
- **borderline**: `y` if a careful reader following the rubric could reasonably decide the other way; else blank.
- **tags** (only if relevant): tag numbers or exact tag phrases from the list below, separated by `;`.
  `none` if no tag fits. Most relevant papers get one or two.
- **notes**: optional, a sentence on why.

Don't change the `aid` column. Send the file back as it is; it is checked on import.

{rubric.full_relevance()}

## Tags

Tag only where the paper's main contribution fits the definition, not where a topic is only mentioned.

{tags}
"""


def import_csv(path: Path, args, annotations: list[dict], set_names: list[str], print_fn) -> int:
    data = path.read_bytes()
    allowed = {aid for name in set_names for aid in load_set(name)["aids"]}
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        print_fn(f"{YELLOW}import:{RESET} {path} is not UTF-8 (save it as \"CSV UTF-8\"); nothing written.")
        return 1
    try:
        rows = read_csv(text, allowed_aids=allowed, taxonomy=list(TAXONOMY))
    except CsvImportError as exc:
        print_fn(f"{YELLOW}import:{RESET} {path} rejected, nothing written:")
        for e in exc.errors:
            print_fn(f"  {e}")
        return 1
    records, skipped = annotations_for(rows, annotations, labeller_id=args.labeller,
                                       run_id=csv_run_id(args.labeller, data), default_rubric_sha=rubric_sha())
    append_annotations(records, args.store)
    print_fn(f"{GREEN}import:{RESET} {len(rows)} answered row(s) from {path}: {len(records)} annotation(s) appended "
             f"to {args.store} as {args.labeller!r}, {skipped} unchanged judgment(s) skipped. Commit evals/.")
    return 0


def fetch_texts_db(db: str | None, aids: list[str]) -> dict[str, tuple[str, str]]:
    """(title, abstract) per aid from `papers`, read-only."""
    from aisafety_pipeline.db import connect

    conn = connect(db)
    try:
        rows = conn.execute("SELECT id, title, summary FROM papers WHERE id = ANY(%s)", (aids,)).fetchall()
    finally:
        conn.close()
    return {r["id"]: (r["title"] or "", r["summary"] or "") for r in rows}


def main(argv: list[str] | None = None, *, input_fn: Callable[[str], str] = input,
         print_fn: Callable[[str], None] = print,
         fetch_texts: Callable[[str | None, list[str]], dict[str, tuple[str, str]]] = fetch_texts_db) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--labeller", required=True, help="Your handle, recorded on every label you give")
    ap.add_argument("--set", action="append", dest="sets", metavar="NAME",
                    help="Only papers in these sets (repeatable; default: every set but the canary)")
    ap.add_argument("--limit", type=positive_int, default=None, help="Review at most N papers this session")
    ap.add_argument("--seed", type=int, default=0, help="Order of the borderline and random buckets")
    ap.add_argument("--db", default=None, help="PostgreSQL DSN for titles and abstracts; defaults to $DATABASE_URL")
    ap.add_argument("--store", type=Path, default=ANNOTATIONS_PATH, help="Annotation store (default: %(default)s)")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--export-csv", type=Path, metavar="PATH",
                      help="Write the queue to a CSV (plus PATH.instructions.md) for an expert to fill in")
    mode.add_argument("--import-csv", type=Path, metavar="PATH",
                      help="Append a filled-in CSV's answers as --labeller's judgments (no DB needed)")
    args = ap.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", args.labeller):
        ap.error("--labeller must be a handle: letters, digits, '.', '_' or '-'")

    annotations = load_annotations(args.store)
    set_names = args.sets or default_set_names()
    if args.import_csv:
        return import_csv(args.import_csv, args, annotations, set_names, print_fn)
    queue = queue_for(set_names, annotations, args.labeller, args.seed)
    if not queue:
        print_fn(f"{GREEN}review:{RESET} nothing left to review for {args.labeller!r} in {', '.join(set_names)}.")
        return 0
    texts = fetch_texts(args.db, [aid for aid, _ in queue])
    missing = [aid for aid, _ in queue if aid not in texts]
    if missing:
        print_fn(f"{YELLOW}review:{RESET} {len(missing)} paper(s) are no longer in `papers`; skipping them.")
        queue = [(aid, b) for aid, b in queue if aid in texts]
    if args.limit is not None:
        queue = queue[: args.limit]

    if args.export_csv:
        counts = {b: sum(1 for _, x in queue if x == b) for b in dict.fromkeys(b for _, b in queue)}
        rubric = Rubric.load()
        rows = [{"aid": aid, "title": texts[aid][0], "abstract": texts[aid][1], "rubric_sha": rubric.sha}
                for aid, _ in queue]
        export_csv(args.export_csv, rows, instructions=instructions(rubric, args.labeller))
        print_fn(f"{GREEN}export:{RESET} {len(rows)} papers ({', '.join(f'{n} {b}' for b, n in counts.items())}) "
                 f"-> {args.export_csv} and {instructions_path(args.export_csv)}. Blind: no judge output, "
                 "no queue buckets.")
        return 0
    print_fn(f"{BLUE}review:{RESET} {len(queue)} papers for {args.labeller!r}; writing to {args.store}")
    print_fn("Answer before you see the judge. Each paper is saved once you answer its last question; "
             "q, Ctrl-C or Ctrl-D quits.")

    session = Session(args.labeller, args.store, Rubric.load(), annotations, input_fn=input_fn, print_fn=print_fn)
    try:
        session.run(queue, texts)
    except (Quit, KeyboardInterrupt, EOFError):
        print_fn("\nstopped.")
    print_fn(f"{GREEN}review:{RESET} {len(session.papers)} paper(s) labelled, {session.written} annotation(s) "
             f"appended to {args.store}. Commit evals/ to keep them.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
