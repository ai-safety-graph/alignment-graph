#!/usr/bin/env python3
"""
Human labelling for stage-2 relevance ("is this paper actually about AI
safety/alignment?"): samples papers that made it past stage 1 and asks you
to judge each one, so the stage-2 centroid filter (at different tau) can be
scored against a fixed yardstick (eval_filter.py). Every answer is appended
to the committed label store (evals/labels/annotations.jsonl) as a
`"kind": "human"` annotation under --labeller, which the default
`prefer-human` gold policy ranks above any LLM label (see evals/README.md).
Papers you have already labelled are skipped. --set also adds each
reviewed paper to that eval set (created if needed), with its stratum.

Scope / known limitation: this samples from `papers` (stage-1 survivors
only), stratified across the current ai_regex_hit / ai_stage2_keep split
so the reviewer sees a mix of clear hits, borderline cases, and current
rejects -- not from `papers_raw`. It can measure stage-2 precision/recall
(at different thresholds), but NOT stage-1 recall,
since papers stage 1's regex already dropped never reach `papers` at all
and so are never sampled here. That's a separate, larger gap (see
CLAUDE.md-adjacent discussion) that would need sampling from `papers_raw`
and embedding candidates that currently never get embedded.

Usage:
    python scripts/build_relevance_eval_set.py --labeller alice --n 30
    python scripts/build_relevance_eval_set.py --labeller alice --n 30 --set relevance-human-v1
"""
from __future__ import annotations

import argparse
import random
import sys
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent.parent / ".env", override=False)
except ImportError:
    pass

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from _labels import (  # noqa: E402
    add_to_set,
    append_annotations,
    human_labelled,
    load_annotations,
    make_annotation,
    now_ts,
)

from aisafety_pipeline.db import connect  # noqa: E402

GREEN = "\033[92m"; YELLOW = "\033[93m"; BLUE = "\033[94m"; RESET = "\033[0m"


SAMPLING_FRAME = ("all of papers (stage-1 survivors), round-robin across (ai_regex_hit, ai_stage2_keep) "
                  "strata (build_relevance_eval_set.py)")


def stratum(row: dict) -> str:
    return f"regex_hit={bool(row['ai_regex_hit'])},stage2_keep={bool(row['ai_stage2_keep'])}"


def prompt_yes_no(prompt: str) -> bool | None:
    while True:
        ans = input(prompt).strip().lower()
        if ans in ("y", "yes"):
            return True
        if ans in ("n", "no"):
            return False
        if ans in ("s", "skip"):
            return None
        print("  please answer y, n, or s (skip)")


def stratified_sample(rows: list[dict], n: int, rng: random.Random) -> list[dict]:
    """Split candidates into (regex_hit, stage2_keep) strata and sample
    roughly evenly across them, so the eval set isn't dominated by
    whichever stratum happens to be largest (usually regex_hit=1,
    stage2_keep=1) -- borderline/rejected papers are exactly the ones
    that best distinguish filtering methods from each other.
    """
    strata: dict[tuple, list[dict]] = {}
    for r in rows:
        key = (bool(r["ai_regex_hit"]), bool(r["ai_stage2_keep"]))
        strata.setdefault(key, []).append(r)
    for group in strata.values():
        rng.shuffle(group)

    out: list[dict] = []
    keys = list(strata.keys())
    i = 0
    while len(out) < n and any(strata.values()):
        key = keys[i % len(keys)]
        if strata[key]:
            out.append(strata[key].pop())
        i += 1
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=None, help="PostgreSQL DSN; defaults to $DATABASE_URL")
    ap.add_argument("--labeller", required=True, help="Your handle, recorded on every label you give")
    ap.add_argument("--n", type=int, default=30, help="Number of new papers to review this session")
    ap.add_argument("--set", default=None, help="Also add each reviewed paper to this eval set")
    ap.add_argument("--seed", type=int, default=None, help="Random seed for sampling (unset = different sample each run)")
    args = ap.parse_args()

    already_reviewed = human_labelled(load_annotations(), args.labeller, "relevant")
    run_id = f"build_relevance_eval_set-{args.labeller}-{now_ts()}"

    conn = connect(args.db)
    try:
        rows = conn.execute(
            """
            SELECT id, title, summary, ai_regex_hit, ai_stage2_keep
            FROM papers
            """
        ).fetchall()
    finally:
        conn.close()

    candidates = [dict(r) for r in rows if r["id"] not in already_reviewed]
    if not candidates:
        print(f"{YELLOW}eval-set:{RESET} no unreviewed papers left.")
        return 0

    rng = random.Random(args.seed)
    batch = stratified_sample(candidates, args.n, rng)

    print(f"{BLUE}eval-set:{RESET} reviewing {len(batch)} papers, "
          f"{len(already_reviewed)} already labelled by {args.labeller!r}\n")
    print("Is this paper actually about AI safety / alignment / governance? y/n/s (skip)\n")

    reviewed = 0
    for r in batch:
        pid, title, summary = r["id"], r["title"], r["summary"]
        print(f"{'-' * 70}\n{BLUE}{pid}{RESET}\n{title}\n")
        print((summary or "")[:500] + ("..." if summary and len(summary) > 500 else ""))
        print(f"\n  [current: regex_hit={bool(r['ai_regex_hit'])} stage2_keep={bool(r['ai_stage2_keep'])}]")

        ans = prompt_yes_no("  Relevant? (y/n/s) ")
        print()
        if ans is None:
            continue
        append_annotations([make_annotation(pid, "relevant", ans, kind="human",
                                            labeller_id=args.labeller, run_id=run_id)])
        reviewed += 1
        if args.set:
            add_to_set(args.set, pid, title, sampling_frame=SAMPLING_FRAME, stratum=stratum(r),
                       description=f"Papers labelled by humans with build_relevance_eval_set.py ({args.set})")

    print(f"{GREEN}eval-set:{RESET} labelled {reviewed} paper(s) -> evals/labels/annotations.jsonl"
          + (f", added to set {args.set!r}" if args.set else "") + ". Commit evals/ to keep them.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
