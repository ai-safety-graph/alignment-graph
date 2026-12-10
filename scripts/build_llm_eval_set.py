#!/usr/bin/env python3
"""
Human labelling for the LLM classification stage (llm_classify.py): samples
stage-2-kept, topic-embedded papers and asks you whether each is relevant
and, if so, which taxonomy phrases apply. Every answer is appended to the
committed label store (evals/labels/annotations.jsonl) as a
`"kind": "human"` annotation under --labeller, which the default
`prefer-human` gold policy ranks above any LLM label (see evals/README.md).

Writes after every paper, so a session can stop at any time. Papers you
have already labelled are skipped; a paper you only judged for relevance
(e.g. in build_relevance_eval_set.py) is asked again, since it still needs
tags. --set also adds each reviewed paper to that eval set (created if
needed), so eval_llm_classify.py --set <name> scores it.

Usage:
    python scripts/build_llm_eval_set.py --labeller alice --n 20
    python scripts/build_llm_eval_set.py --labeller alice --n 20 --set llm-human-v1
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
    human_done_for_llm_set,
    load_annotations,
    make_annotation,
    now_ts,
)
from _sampling import uniform_sample  # noqa: E402

from aisafety_pipeline.db import connect  # noqa: E402
from aisafety_pipeline.taxonomy import TAXONOMY  # noqa: E402

GREEN = "\033[92m"; YELLOW = "\033[93m"; BLUE = "\033[94m"; RESET = "\033[0m"


SAMPLING_FRAME = "papers WHERE ai_stage2_keep AND embedding_topic IS NOT NULL, uniform random (build_llm_eval_set.py)"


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


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=None, help="PostgreSQL DSN; defaults to $DATABASE_URL")
    ap.add_argument("--labeller", required=True, help="Your handle, recorded on every label you give")
    ap.add_argument("--n", type=int, default=30, help="Number of new papers to review this session")
    ap.add_argument("--set", default=None, help="Also add each reviewed paper to this eval set")
    ap.add_argument("--seed", type=int, default=None, help="Random seed for sampling (unset = different sample each run)")
    args = ap.parse_args()

    already_reviewed = human_done_for_llm_set(load_annotations(), args.labeller)
    run_id = f"build_llm_eval_set-{args.labeller}-{now_ts()}"

    conn = connect(args.db)
    try:
        rows = conn.execute(
            """
            SELECT id, title, summary FROM papers
            WHERE ai_stage2_keep AND embedding_topic IS NOT NULL
            ORDER BY id
            """
        ).fetchall()
    finally:
        conn.close()

    candidates = [r for r in rows if r["id"] not in already_reviewed]
    if not candidates:
        print(f"{YELLOW}eval-set:{RESET} no unreviewed kept+embedded papers left.")
        return 0

    batch = uniform_sample(candidates, args.n, random.Random(args.seed))

    print(f"{BLUE}eval-set:{RESET} reviewing {len(batch)} papers, "
          f"{len(already_reviewed)} already labelled by {args.labeller!r}\n")
    print("First: is this paper actually about AI safety / alignment / governance? y/n/s (skip)")
    print("If yes, you'll then be asked y/n for each taxonomy phrase.\n")

    reviewed = 0
    for r in batch:
        pid, title, summary = r["id"], r["title"], r["summary"]
        print(f"{'-' * 70}\n{BLUE}{pid}{RESET}\n{title}\n")
        print((summary or "")[:500] + ("..." if summary and len(summary) > 500 else ""))
        print()

        relevant = prompt_yes_no("  Relevant? (y/n/s) ")
        print()
        if relevant is None:
            continue

        tags: dict[str, bool] = {}
        if relevant:
            print("  Which taxonomy phrases apply?")
            for phrase in TAXONOMY:
                ans = prompt_yes_no(f"    {phrase}? (y/n/s) ")
                if ans is None:
                    break
                tags[phrase] = ans
            print()

        human = {"kind": "human", "labeller_id": args.labeller, "run_id": run_id}
        records = [make_annotation(pid, "relevant", relevant, **human)]
        if tags:
            records.append(make_annotation(pid, "tags", tags, **human))
        append_annotations(records)
        reviewed += 1
        if args.set:
            add_to_set(args.set, pid, title, sampling_frame=SAMPLING_FRAME,
                       description=f"Papers labelled by humans with build_llm_eval_set.py ({args.set})")

    print(f"{GREEN}eval-set:{RESET} labelled {reviewed} paper(s) -> evals/labels/annotations.jsonl"
          + (f", added to set {args.set!r}" if args.set else "") + ". Commit evals/ to keep them.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
