"""
CSV export and import of human labels, for experts who won't run the repo
(review_labels.py --export-csv / --import-csv). Stdlib only.

The CSV has one row per paper:

    aid, title, abstract, rubric_sha, relevant, borderline, tags, notes

The first four columns are filled on export; the expert fills the last
four. A sidecar `<file>.instructions.md` carries the rubric's relevance
section and the numbered tag list. The export is blind: it holds no judge
or classifier output, and not the queue bucket either, since "contested"
or "judge-borderline" would say what the judge did. It is written as
UTF-8 with a byte-order mark, so Excel shows accents correctly.

Answers:
A row with every cell blank (a spreadsheet's trailing empty row) is
ignored. A file that isn't UTF-8 is rejected with a message: save it as
"CSV UTF-8".

- relevant: y / n (also yes, no, true, false, 1, 0). Blank = not reviewed;
  the row is skipped, and its other answer columns must be blank too.
- borderline: y / n, blank = n.
- tags (only when relevant = y): tag numbers or exact tag phrases,
  separated by `;` or `,`. `none` = no tag fits. Blank = tags not reviewed.
  Listing tags reviews every phrase: the listed ones true, the rest false.
- notes: free text, stored as the annotation's rationale.

Import validates every row before writing anything; any error rejects the
whole file. It is idempotent: a row whose judgment equals the labeller's
latest judgment of that paper already in the store is skipped, so
importing the same file twice writes nothing, and a changed answer is
appended as a newer judgment (the store is append-only; the latest wins).
"""
from __future__ import annotations

import csv
import hashlib
import io
import re
from dataclasses import dataclass
from pathlib import Path

from _labels import index_annotations, make_annotation, parse_ts

COLUMNS = ("aid", "title", "abstract", "rubric_sha", "relevant", "borderline", "tags", "notes")
ANSWER_COLUMNS = ("relevant", "borderline", "tags", "notes")
_YES = {"y", "yes", "true", "1"}
_NO = {"n", "no", "false", "0"}
_RUBRIC_SHA = re.compile(r"[0-9a-f]{12}")


class CsvImportError(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__("\n".join(errors))
        self.errors = errors


def instructions_path(csv_path: Path) -> Path:
    return csv_path.with_name(csv_path.stem + ".instructions.md")


def export_csv(path: Path, rows: list[dict], *, instructions: str) -> int:
    """Write `rows` (dicts with aid, bucket, title, abstract, rubric_sha)
    with blank answer columns, plus the instructions sidecar."""
    path = Path(path)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        for r in rows:
            w.writerow({**{c: "" for c in ANSWER_COLUMNS}, **{c: r[c] for c in COLUMNS if c in r}})
    instructions_path(path).write_text(instructions, encoding="utf-8")
    return len(rows)


def _yes_no(value: str) -> bool | None:
    v = value.strip().lower()
    if v in _YES:
        return True
    if v in _NO:
        return False
    raise ValueError(value)


def parse_tags(value: str, taxonomy: list[str]) -> dict[str, bool] | None:
    """A tags cell as a full taxonomy dict, or None when blank."""
    v = value.strip()
    if not v:
        return None
    if v.lower() == "none":
        return {p: False for p in taxonomy}
    by_name = {p.lower(): p for p in taxonomy}
    picked: set[str] = set()
    for token in (t.strip() for t in v.replace(";", ",").split(",")):
        if not token:
            continue
        if token.isdigit() and 1 <= int(token) <= len(taxonomy):
            picked.add(taxonomy[int(token) - 1])
        elif token.lower() in by_name:
            picked.add(by_name[token.lower()])
        else:
            raise ValueError(token)
    return {p: (p in picked) for p in taxonomy}


@dataclass(frozen=True)
class Row:
    aid: str
    relevant: bool
    borderline: bool
    tags: dict[str, bool] | None
    note: str
    rubric_sha: str | None


def read_csv(text: str, *, allowed_aids: set[str], taxonomy: list[str]) -> list[Row]:
    """Parse and validate a filled-in CSV. Raises CsvImportError listing
    every problem. Rows with a blank `relevant` are left out."""
    reader = csv.DictReader(io.StringIO(text))
    missing = [c for c in ("aid", *ANSWER_COLUMNS) if c not in (reader.fieldnames or [])]
    if missing:
        raise CsvImportError([f"missing column(s): {', '.join(missing)}"])
    errors: list[str] = []
    rows: list[Row] = []
    seen: set[str] = set()
    for lineno, raw in enumerate(reader, 2):
        if not any((v or "").strip() for v in raw.values() if isinstance(v, str)):
            continue  # an empty row, e.g. a spreadsheet's trailing one
        cell = {k: (raw.get(k) or "").strip() for k in ("aid", "rubric_sha", *ANSWER_COLUMNS)}
        where = f"line {lineno}"
        aid = cell["aid"]
        if aid not in allowed_aids:
            errors.append(f"{where}: aid {aid!r} is not in the given set(s)")
            continue
        if aid in seen:
            errors.append(f"{where}: {aid} appears more than once")
            continue
        seen.add(aid)
        if not cell["relevant"]:
            if any(cell[c] for c in ("borderline", "tags", "notes")):
                errors.append(f"{where}: answers given but 'relevant' is blank")
            continue
        try:
            relevant = _yes_no(cell["relevant"])
        except ValueError:
            errors.append(f"{where}: relevant must be y or n, not {cell['relevant']!r}")
            continue
        try:
            borderline = _yes_no(cell["borderline"]) if cell["borderline"] else False
        except ValueError:
            errors.append(f"{where}: borderline must be y, n or blank, not {cell['borderline']!r}")
            continue
        try:
            tags = parse_tags(cell["tags"], taxonomy)
        except ValueError as exc:
            errors.append(f"{where}: unknown tag {exc.args[0]!r} (use 1-{len(taxonomy)}, an exact tag phrase, or none)")
            continue
        if tags is not None and not relevant:
            errors.append(f"{where}: tags given for a paper marked not relevant")
            continue
        if cell["rubric_sha"] and not _RUBRIC_SHA.fullmatch(cell["rubric_sha"]):
            # A spreadsheet may have turned the hash into a number.
            errors.append(f"{where}: rubric_sha {cell['rubric_sha']!r} is not a 12-character hex rubric version")
            continue
        rows.append(Row(aid, relevant, borderline, tags, cell["notes"], cell["rubric_sha"] or None))
    if errors:
        raise CsvImportError(errors)
    return rows


def _latest_mine(index: dict, aid: str, task: str, labeller_id: str) -> dict | None:
    mine = [a for a in index.get((aid, task), [])
            if a["labeller"]["kind"] == "human" and a["labeller"]["id"] == labeller_id]
    return max(enumerate(mine), key=lambda ia: (parse_ts(ia[1]["ts"]), ia[0]))[1] if mine else None


def annotations_for(rows: list[Row], annotations: list[dict], *, labeller_id: str, run_id: str,
                    default_rubric_sha: str) -> tuple[list[dict], int]:
    """The annotations to append for `rows`, and how many judgments were
    skipped because the labeller's latest one already says the same."""
    index = index_annotations(annotations)
    out: list[dict] = []
    skipped = 0
    for r in rows:
        common = {"kind": "human", "labeller_id": labeller_id, "run_id": run_id,
                  "rubric_sha": r.rubric_sha or default_rubric_sha, "rationale": r.note, "borderline": r.borderline}
        wanted = [("relevant", r.relevant)] + ([("tags", r.tags)] if r.tags is not None else [])
        for task, value in wanted:
            latest = _latest_mine(index, r.aid, task, labeller_id)
            if latest is not None and (latest["value"], latest["borderline"], latest["rationale"]) == (
                    value, r.borderline, r.note):
                skipped += 1
                continue
            out.append(make_annotation(r.aid, task, value, **common))
    return out, skipped


def csv_run_id(labeller_id: str, data: bytes) -> str:
    return f"csv-{labeller_id}-{hashlib.sha256(data).hexdigest()[:12]}"
