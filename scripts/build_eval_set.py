#!/usr/bin/env python3
"""
Build the Session C eval sets under evals/sets/, reproducibly. Each set
answers one question and is scored on its own; never pool two sets into one
metric.

- random-relevant-v1: the 300 papers of the 2026-12-07 prompt A/B, drawn at
  random from `llm_relevant = true` with `setseed(0.42)`. The A/B file is the
  only record of that draw (the query no longer reproduces it as `papers`
  grows), so the set is read from it and lines up with the A/B data.
  Estimates production precision.
- random-rejected-v1: a seeded hash draw (scripts/_sampling.hash_sample) from
  the papers the classifier rejected (`ai_stage2_keep AND llm_relevant =
  false`) that were classified before --as-of. With random-relevant-v1 and the
  two frame sizes, it gives a recall estimate within the stage-2 frame.
- borderline-v1: a regression set of known hard cases: the papers whose
  verdict flipped between the two A/B prompts, the 6 known contradiction
  cases, the relevant papers with no tags (classified before --as-of), and
  2604.16224. A paper's stratum lists every group it is in.

Sets are written unlabelled; scripts/judge_labels.py labels them. `created`
is --as-of, and the DB frames only take papers classified before --as-of,
so a rebuild writes byte-identical files as long as no paper in a frame has
been reclassified (or re-filtered by stage 2) since: --as-of freezes the
frames against new papers, not against changed verdicts. The committed set
file is therefore the record, not the rebuild. An existing set file is never
changed: a rebuild that differs is refused, and --check exits 1 on a
difference or a missing file. Reads the database in a read-only transaction.

Usage:
    python scripts/build_eval_set.py --as-of 2026-12-10                  # all three sets
    python scripts/build_eval_set.py --as-of 2026-12-10 --set borderline-v1
    python scripts/build_eval_set.py --as-of 2026-12-10 --check          # rebuild, compare, write nothing
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import date
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent.parent / ".env", override=False)
except ImportError:
    pass

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from _labels import LabelStoreError, make_set, set_path  # noqa: E402
from _sampling import hash_sample  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
DEFAULT_AB_FILE = REPO / "data" / "prompt_compare" / "2026-12-07-reason-first.jsonl"
SCRIPT = "scripts/build_eval_set.py"

# The 6 known contradiction cases of the A/B (docs/llm-classify-reliability.md):
# papers marked relevant whose reason argued against the verdict. Same order
# as KNOWN in data/prompt_compare/compare.py.
KNOWN_CONTRADICTIONS = [
    "https://arxiv.org/abs/2611.15041",
    "https://arxiv.org/abs/2503.02077",
    "https://arxiv.org/abs/2605.10716",
    "https://arxiv.org/abs/2609.35448",
    "https://arxiv.org/abs/2607.18163",
    "https://arxiv.org/abs/2406.11370",
]
# The FAccT participatory-design paper the deployment rule was argued over
# (rubric v2 rules it relevant).
EXTRA = ["https://arxiv.org/abs/2604.16224"]

# Borderline groups, in the order their names are joined into a stratum.
BORDERLINE_GROUPS = ("ab-flip", "contradiction", "untagged", "deployment-ruling")

AB_QUERY = ("select id, title, summary, llm_reason from papers where llm_relevant and summary is not null "
            "and id <> all(KNOWN) order by random() limit 300  -- after SELECT setseed(0.42)")


# --- pure helpers (no DB) ------------------------------------------------------


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_ab(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def ab_sample_ids(records: list[dict]) -> list[str]:
    """The random-sample papers of the A/B, in draw order."""
    return [r["id"] for r in records if r["group"] == "sample"]


def ab_flips(records: list[dict], group: str = "sample") -> list[str]:
    """Papers of `group` whose verdict differs between the old and new prompt.
    A record where either side errored has no verdict and is not a flip."""
    out = []
    for r in records:
        if r["group"] != group or "error" in r["old"] or "error" in r["new"]:
            continue
        if r["old"]["relevant"] != r["new"]["relevant"]:
            out.append(r["id"])
    return out


def borderline_strata(groups: dict[str, list[str]]) -> tuple[list[str], dict[str, str]]:
    """Merge the borderline groups into (aids, strata). Aids keep first-seen
    order, walking the groups in BORDERLINE_GROUPS order. A paper's stratum is
    every group it is in, joined with '+' in that same order."""
    unknown = set(groups) - set(BORDERLINE_GROUPS)
    if unknown:
        raise ValueError(f"unknown borderline groups: {sorted(unknown)}")
    aids: list[str] = []
    member: dict[str, list[str]] = {}
    for g in BORDERLINE_GROUPS:
        for aid in groups.get(g, []):
            if aid not in member:
                aids.append(aid)
                member[aid] = []
            if g not in member[aid]:
                member[aid].append(g)
    return aids, {aid: "+".join(member[aid]) for aid in aids}


def clean_title(title: str) -> str:
    from aisafety_pipeline.text_fix import fix_mojibake
    return " ".join((fix_mojibake(title) or "").split())


def created_ts(as_of: date) -> str:
    return f"{as_of.isoformat()}T00:00:00Z"


def render(s: dict) -> str:
    """Exactly what save_set writes, so a rebuild can be compared byte for byte."""
    return json.dumps(s, indent=2, ensure_ascii=False) + "\n"


# --- set definitions -------------------------------------------------------------


def build_random_relevant(conn, ab_path: Path, as_of: date) -> dict:
    records = load_ab(ab_path)
    aids = ab_sample_ids(records)
    titles = fetch_titles(conn, aids)
    # Counted at --as-of and within stage 2, like random-rejected-v1's frame, so
    # the two frame sizes describe the same population. The draw itself was
    # made on 2026-12-07 (see sampling_frame).
    frame_size = conn.execute(
        "SELECT count(*) AS n FROM papers WHERE ai_stage2_keep AND llm_relevant AND summary IS NOT NULL "
        "AND llm_classified_at < %s",
        (as_of,)).fetchone()["n"]
    return make_set(
        "random-relevant-v1",
        description=("Random sample of papers production marked relevant (llm_relevant = true): the 300-paper "
                     "sample of the 2026-12-07 prompt A/B. Estimates production precision (score the stored "
                     "verdicts with eval_llm_classify.py --stored). Score on its own; never pool with another set."),
        sampling_frame=(f"papers WHERE llm_relevant AND summary IS NOT NULL on 2026-12-07, minus the 6 known "
                        f"contradiction cases; drawn by `{AB_QUERY}`. That query no longer reproduces the draw, "
                        f"so the aids are read from the A/B results file "
                        f"(data/prompt_compare/{ab_path.name}, git-ignored, sha256 {file_sha256(ab_path)[:12]}), "
                        f"group 'sample', in draw order. Frame size now (ai_stage2_keep, classified before {as_of.isoformat()}; papers classified "
                        f"after the 2026-12-07 draw are counted but could not be drawn): {frame_size}."),
        aids=aids,
        strata={aid: "ab-sample" for aid in aids},
        titles=titles,
        created=created_ts(as_of),
    )


def build_random_rejected(conn, n: int, seed: int, as_of: date) -> dict:
    rows = conn.execute(
        """
        SELECT id FROM papers
        WHERE ai_stage2_keep AND llm_relevant = false AND summary IS NOT NULL
          AND llm_classified_at < %s
        """,
        (as_of,),
    ).fetchall()
    frame = [r["id"] for r in rows]
    aids = hash_sample(frame, n, seed)
    return make_set(
        "random-rejected-v1",
        description=("Random sample of papers the LLM classifier rejected (stage-2 kept, llm_relevant = false). "
                     "With random-relevant-v1 and both frame sizes it gives a recall estimate within the stage-2 "
                     "frame. Score on its own; never pool with another set."),
        sampling_frame=(f"papers WHERE ai_stage2_keep AND llm_relevant = false AND summary IS NOT NULL AND "
                        f"llm_classified_at < {as_of.isoformat()} ({len(frame)} papers); the {n} with the smallest "
                        f"sha256('{seed}:' || aid) ({SCRIPT} --seed {seed} --as-of {as_of.isoformat()})."),
        aids=aids,
        strata={aid: "llm-rejected" for aid in aids},
        titles=fetch_titles(conn, aids),
        created=created_ts(as_of),
    )


def build_borderline(conn, ab_path: Path, as_of: date) -> dict:
    records = load_ab(ab_path)
    untagged = [r["id"] for r in conn.execute(
        """
        SELECT id FROM papers
        WHERE llm_relevant AND coalesce(cardinality(llm_tags), 0) = 0 AND llm_classified_at < %s
        ORDER BY id
        """,
        (as_of,),
    ).fetchall()]
    groups = {
        "ab-flip": ab_flips(records),
        "contradiction": KNOWN_CONTRADICTIONS,
        "untagged": untagged,
        "deployment-ruling": EXTRA,
    }
    aids, strata = borderline_strata(groups)
    sizes = ", ".join(f"{g} {len(groups[g])}" for g in BORDERLINE_GROUPS)
    return make_set(
        "borderline-v1",
        description=("Regression set of known hard cases: A/B verdict flips, known reason/verdict contradictions, "
                     "relevant papers with no tags, and the deployment-rule paper 2604.16224. Not a random sample: "
                     "its metrics say nothing about production rates. Score and report on its own."),
        sampling_frame=(f"Groups ({sizes}; a paper's stratum lists every group it is in): "
                        f"ab-flip = 'sample' papers whose verdict differs between the old and new prompt in "
                        f"data/prompt_compare/{ab_path.name} (sha256 {file_sha256(ab_path)[:12]}); contradiction = "
                        f"the 6 known cases of docs/llm-classify-reliability.md; untagged = papers WHERE llm_relevant "
                        f"AND no llm_tags AND llm_classified_at < {as_of.isoformat()}; deployment-ruling = 2604.16224. "
                        f"({SCRIPT} --as-of {as_of.isoformat()})"),
        aids=aids,
        strata=strata,
        titles=fetch_titles(conn, aids),
        created=created_ts(as_of),
    )


def fetch_titles(conn, aids: list[str]) -> dict[str, str]:
    rows = conn.execute("SELECT id, title FROM papers WHERE id = ANY(%s)", (aids,)).fetchall()
    titles = {r["id"]: clean_title(r["title"]) for r in rows}
    missing = [aid for aid in aids if aid not in titles]
    if missing:
        raise LabelStoreError(f"{len(missing)} paper(s) not in `papers`: {missing[:3]}")
    return {aid: titles[aid] for aid in aids}


SETS = ("random-relevant-v1", "random-rejected-v1", "borderline-v1")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--set", action="append", dest="sets", choices=SETS,
                    help="Build only this set (repeatable; default: all three)")
    ap.add_argument("--as-of", required=True, type=date.fromisoformat,
                    help="Freeze the DB frames to papers classified before this date (YYYY-MM-DD); also `created`")
    ap.add_argument("--seed", type=int, default=42, help="Seed for random-rejected-v1 (default: 42)")
    ap.add_argument("--n-rejected", type=int, default=150, help="Size of random-rejected-v1 (default: 150)")
    ap.add_argument("--ab-file", type=Path, default=DEFAULT_AB_FILE, help="The 2026-12-07 A/B results file")
    ap.add_argument("--check", action="store_true", help="Rebuild and compare with the files; write nothing")
    ap.add_argument("--db", default=None, help="PostgreSQL DSN; defaults to $DATABASE_URL")
    args = ap.parse_args()

    names = args.sets or list(SETS)
    if any(n != "random-rejected-v1" for n in names) and not args.ab_file.exists():
        print(f"A/B file {args.ab_file} not found (git-ignored; it lives only on the machine that ran the A/B).")
        return 1

    from aisafety_pipeline.db import connect

    conn = connect(args.db)
    try:
        # Every query below runs in this one transaction (nothing commits). connect()
        # already ran a SELECT in it, which is fine: Postgres refuses a switch to
        # read-write after the first query, not a switch to read-only.
        conn.execute("SET TRANSACTION READ ONLY")
        built = {}
        for name in names:
            if name == "random-relevant-v1":
                built[name] = build_random_relevant(conn, args.ab_file, args.as_of)
            elif name == "random-rejected-v1":
                built[name] = build_random_rejected(conn, args.n_rejected, args.seed, args.as_of)
            else:
                built[name] = build_borderline(conn, args.ab_file, args.as_of)
    finally:
        conn.close()

    status = 0
    for name, s in built.items():
        path = set_path(name)
        text = render(s)
        strata = {}
        for st in s["strata"].values():
            strata[st] = strata.get(st, 0) + 1
        summary = f"{len(s['aids'])} papers, strata {strata}"
        if path.exists():
            same = path.read_text(encoding="utf-8") == text
            print(f"{name}: {'identical to' if same else 'DIFFERS from'} {path} ({summary})")
            if not same:
                status = 1
            continue
        if args.check:
            print(f"{name}: {path} does not exist yet ({summary})")
            status = 1
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        print(f"{name}: wrote {path} ({summary})")
    if status and args.check:
        print("--check: a set file is missing or differs from its rebuild.")
    elif status:
        print("A set file differs from its rebuild; sets are never changed in place. Bump the version instead.")
    return status


if __name__ == "__main__":
    sys.exit(main())
