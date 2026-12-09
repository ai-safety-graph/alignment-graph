#!/usr/bin/env python3
"""
One-off migration (run 2026-12-08, kept for the record): turn the legacy
label files into the committed label store under evals/.

    data/llm_eval_set.json       -> evals/sets/llm-v1.json
    data/relevance_eval_set.json -> evals/sets/relevance-v1.json
    both                         -> evals/labels/annotations.jsonl

The legacy files say only `"labeled_by": "claude"`: no model, prompt or
rubric was recorded. Each label therefore becomes an annotation with
labeller {"kind": "llm", "id": "claude-unrecorded", "prompt_sha": null}
and `"legacy": true`, which the gold policy ranks below any recorded
judge (see evals/README.md). Not human labels, despite the old builders'
docstrings.

The llm set reviewed tags only for papers labelled relevant, so only those
get a `tags` annotation. Titles go through text_fix.fix_mojibake, since
some were harvested before the charset fix.

Refuses to run if a target set already exists, so it can't append the
same annotations twice.

Usage:
    python scripts/migrate_eval_sets.py
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from _labels import (  # noqa: E402
    ANNOTATIONS_PATH,
    LEGACY_LABELLER_ID,
    append_annotations,
    make_annotation,
    make_set,
    save_set,
    set_path,
)

from aisafety_pipeline.text_fix import fix_mojibake  # noqa: E402

LEGACY_SOURCES = {
    "llm-v1": {
        "path": "data/llm_eval_set.json",
        "description": (
            "Legacy set for the LLM classification stage (relevance and tags), migrated from "
            "data/llm_eval_set.json. Labels were made by Claude with no model, prompt or rubric "
            "recorded; tags were reviewed only for papers labelled relevant."
        ),
        "sampling_frame": (
            "papers WHERE ai_stage2_keep AND embedding_topic IS NOT NULL, uniform random "
            "(build_llm_eval_set.py, seed not recorded)"
        ),
    },
    "relevance-v1": {
        "path": "data/relevance_eval_set.json",
        "description": (
            "Legacy set for the stage-2 centroid filter (relevance only), migrated from "
            "data/relevance_eval_set.json. Labels were made by Claude with no model, prompt or "
            "rubric recorded."
        ),
        "sampling_frame": (
            "all of papers (stage-1 survivors), round-robin across (ai_regex_hit, ai_stage2_keep) "
            "strata (build_relevance_eval_set.py, seed and per-paper strata not recorded)"
        ),
    },
}


def migrate(set_name: str, legacy: dict, *, description: str, sampling_frame: str,
            created: str) -> tuple[dict, list[dict]]:
    """(set, annotations) for one legacy label file. Pure: writes nothing."""
    run_id = f"legacy-{set_name}"
    aids = sorted(legacy)
    annotations: list[dict] = []
    for aid in aids:
        entry = legacy[aid]
        common = {"kind": "llm", "labeller_id": LEGACY_LABELLER_ID, "run_id": run_id,
                  "ts": created, "legacy": True}
        annotations.append(make_annotation(aid, "relevant", entry["relevant"], **common))
        if entry.get("tags"):
            annotations.append(make_annotation(aid, "tags", dict(entry["tags"]), **common))
    s = make_set(
        set_name,
        description=description,
        sampling_frame=sampling_frame,
        aids=aids,
        titles={aid: fix_mojibake(legacy[aid].get("title") or "") for aid in aids},
        created=created,
    )
    return s, annotations


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.parse_args()

    for name in LEGACY_SOURCES:
        if set_path(name).exists():
            print(f"migrate: {set_path(name)} already exists -- this migration has already run.")
            return 1

    outputs = []
    for name, src in LEGACY_SOURCES.items():
        path = Path(src["path"])
        legacy = json.loads(path.read_text(encoding="utf-8"))
        # The legacy files carry no dates; their last-modified time is the
        # closest record of when the labels were made.
        created = datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        outputs.append(migrate(name, legacy, description=src["description"],
                               sampling_frame=src["sampling_frame"], created=created))

    for s, anns in outputs:
        written = save_set(s)
        append_annotations(anns)
        print(f"migrate: {written} ({len(s['aids'])} papers), {len(anns)} annotations -> {ANNOTATIONS_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
