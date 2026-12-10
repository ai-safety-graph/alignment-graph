#!/usr/bin/env python3
"""
Seed the prediction cache (data/llm_cache/, see _llm_cache.py) from live
eval_llm_classify runs already in the run log, so predictions that were
paid for before the cache existed are never paid for again.

Each run's predictions go into the lowest free repeat for each paper, so
the first live run of a prompt on a set becomes repeat 0. Only schema-2+
live runs with a recorded model and prompt_sha qualify (stored-verdict
runs and schema-1 records are skipped). Safe to re-run: a record already
imported is skipped.

Usage:
    python scripts/seed_llm_cache.py
    python scripts/seed_llm_cache.py --log data/eval_runs.jsonl --dry-run
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from _eval_common import RUN_LOG_PATH
from _llm_cache import LlmCache, import_skip_reason


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--log", type=Path, default=RUN_LOG_PATH, help="Run log to read (default: %(default)s)")
    ap.add_argument("--dry-run", action="store_true", help="Only list which records qualify")
    args = ap.parse_args()

    cache = LlmCache()
    for i, line in enumerate(args.log.read_text(encoding="utf-8").splitlines()):
        if not line.strip():
            continue
        record = json.loads(line)
        label = f"line {i} {record.get('ts')} {record.get('script')} {(record.get('eval_set') or {}).get('name')}"
        if args.dry_run:
            print(f"{label}: {import_skip_reason(record) or 'qualifies'}")
            continue
        result = cache.import_run_record(record)
        print(f"{label}: {f'{result} prediction(s) cached' if isinstance(result, int) else f'skipped ({result})'}")
    if not args.dry_run:
        print("\ncache entries:")
        for (model, sha), n in cache.counts().items():
            print(f"  {model} / {sha}: {n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
