"""No eval-set paper may also be a few-shot example in the classifier's
prompt: the classifier would be scored on a paper it was shown the answer
for. The few-shot examples are invented, with no arXiv id, so compare
normalised titles."""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from _labels import SETS_DIR, load_set  # noqa: E402

from aisafety_pipeline.llm_classify import _FEW_SHOT_EXAMPLES  # noqa: E402


def _norm(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


def test_no_eval_set_title_matches_a_few_shot_example():
    few_shot = {_norm(ex["title"]) for ex in _FEW_SHOT_EXAMPLES}
    set_paths = sorted(SETS_DIR.glob("*.json"))
    assert set_paths, "no eval sets found under evals/sets"
    leaks = []
    for path in set_paths:
        s = load_set(str(path))
        missing = [aid for aid in s["aids"] if not s["titles"].get(aid)]
        assert not missing, f"{path.name}: papers without a title can't be checked: {missing[:3]}"
        leaks += [(path.name, t) for t in s["titles"].values() if _norm(t) in few_shot]
    assert not leaks, f"eval-set papers that are also few-shot examples: {leaks}"
