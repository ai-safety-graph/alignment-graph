#!/usr/bin/env python3
"""
Build evals/sets/review-split-v1.json: the papers whose three classifier
runs disagreed in Session D's 2026-12-10 `eval_llm_classify.py --repeats 3`
runs (13 on random-relevant-v1, 9 on borderline-v1; 16 papers, since 6
are in both sets). Run once and kept for the record, like
make_canary_set.py.

This is a **review queue**, not a set to score: scripts/review_labels.py
offers these papers to human labellers right after the contested ones,
because a split classifier on a paper the judge decided is the cheapest
human label with the most information. Scoring the classifier on it
would measure a set chosen by the classifier's own instability.

The split aids live only in the git-ignored run log
(data/eval_runs.jsonl, `metrics.flip.split_aids`); this script freezes
them into a committed file so the queue is the same on any machine. Each
paper's stratum is the set (or sets, joined by "+") it split on. Titles
come from those sets' files. No API calls and no DB access.

Usage:
    python scripts/make_review_split_set.py           # write the set
    python scripts/make_review_split_set.py --check   # compare, write nothing
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from _eval_common import RUN_LOG_PATH  # noqa: E402
from _labels import REPO_ROOT, load_set, make_set, set_path  # noqa: E402

NAME = "review-split-v1"
SOURCE_SETS = ("random-relevant-v1", "borderline-v1")
RUN_DATE = "2026-12-10"
REPEATS = 3


def split_records(records: list[dict]) -> dict[str, dict]:
    """The run-log record per source set: a live eval_llm_classify run of
    that set with REPEATS repeats on RUN_DATE. Exactly one per set. (The
    run log stores `extra` keys such as mode and repeats at top level.)"""
    out: dict[str, dict] = {}
    for r in records:
        name = (r.get("eval_set") or {}).get("name")
        if (r.get("script") == "eval_llm_classify" and r.get("schema", 0) >= 2 and name in SOURCE_SETS
                and r.get("mode") == "live" and r.get("repeats") == REPEATS and r.get("limit") is None
                and str(r.get("ts", "")).startswith(RUN_DATE)):
            if name in out:
                raise SystemExit(f"more than one {REPEATS}-repeat run of {name} on {RUN_DATE}; pick one by hand")
            out[name] = r
    missing = [s for s in SOURCE_SETS if s not in out]
    if missing:
        raise SystemExit(f"no {REPEATS}-repeat run on {RUN_DATE} for {missing} in {RUN_LOG_PATH}")
    return out


def build(records: list[dict]) -> dict:
    by_set = split_records(records)
    strata: dict[str, list[str]] = {}
    titles: dict[str, str] = {}
    for name in SOURCE_SETS:
        source = load_set(name)
        for aid in by_set[name]["metrics"]["flip"]["split_aids"]:
            strata.setdefault(aid, []).append(name)
            titles[aid] = source["titles"].get(aid, "")
    aids = sorted(strata)
    runs = ", ".join(f"{n} run {by_set[n]['ts']} ({len(by_set[n]['metrics']['flip']['split_aids'])} split)"
                     for n in SOURCE_SETS)
    return make_set(
        NAME,
        description=("Review queue, not a set to score: papers whose 3 classifier runs disagreed on relevance "
                     "in Session D. scripts/review_labels.py offers them to humans after the contested papers."),
        sampling_frame=(f"metrics.flip.split_aids of the {RUN_DATE} eval_llm_classify.py --repeats {REPEATS} "
                        f"run-log records: {runs}; stratum = the set(s) a paper split on"),
        aids=aids,
        strata={aid: "+".join(strata[aid]) for aid in aids},
        titles={aid: titles[aid] for aid in aids},
        created=f"{RUN_DATE}T00:00:00Z",
    )


def render(s: dict) -> str:
    return json.dumps(s, indent=2, ensure_ascii=False) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run-log", type=Path, default=REPO_ROOT / RUN_LOG_PATH)
    ap.add_argument("--check", action="store_true", help="Compare with the committed file; write nothing")
    args = ap.parse_args()

    if not args.run_log.exists():
        print(f"{args.run_log} not found: it is git-ignored local data, so this script only runs where Session D's "
              "runs were made. The committed set is the record.")
        return 1
    records = [json.loads(line) for line in args.run_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    text = render(build(records))
    path = set_path(NAME)
    if path.exists():
        if path.read_text(encoding="utf-8") == text:
            print(f"{path.relative_to(REPO_ROOT)} is up to date.")
            return 0
        print(f"{path.relative_to(REPO_ROOT)} differs from its rebuild; sets are never changed in place.")
        return 1
    if args.check:
        print(f"{path.relative_to(REPO_ROOT)} is missing.")
        return 1
    path.write_text(text, encoding="utf-8")
    print(f"wrote {path.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
