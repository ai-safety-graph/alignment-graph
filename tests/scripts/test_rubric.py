"""The labelling rubric (evals/rubric.md) must stay in step with the
taxonomy the classifier and the judge tag with, and must be complete."""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

from _labels import RUBRIC_PATH, rubric_sha  # noqa: E402

from aisafety_pipeline.taxonomy import TAXONOMY  # noqa: E402


def _text() -> str:
    return RUBRIC_PATH.read_text(encoding="utf-8")


def test_every_taxonomy_phrase_has_a_tag_section():
    headings = set(re.findall(r"^### (.+)$", _text(), flags=re.MULTILINE))
    assert set(TAXONOMY) <= headings, f"missing tag sections: {sorted(set(TAXONOMY) - headings)}"


def test_tag_sections_are_only_taxonomy_phrases():
    tag_part = _text().split("## 2. Tags", 1)[1]
    headings = re.findall(r"^### (.+)$", tag_part, flags=re.MULTILINE)
    assert headings == list(TAXONOMY)


def test_no_undecided_markers():
    assert not re.search(r"\b(TODO|TBD|FIXME|UNDECIDED)\b", _text())


def test_rubric_sha_is_short_and_stable(tmp_path):
    sha = rubric_sha()
    assert re.fullmatch(r"[0-9a-f]{12}", sha)
    assert rubric_sha() == sha
    other = tmp_path / "rubric.md"
    other.write_bytes(RUBRIC_PATH.read_bytes() + b"\n")
    assert rubric_sha(other) != sha
