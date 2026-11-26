"""
Shared helpers for the offline eval scripts (eval_filter.py,
eval_llm_classify.py). Stdlib only, so it can be imported and unit-tested
without the pipeline's heavy dependencies.
"""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path

GREEN = "\033[92m"; YELLOW = "\033[93m"; BLUE = "\033[94m"; RESET = "\033[0m"


@dataclass(frozen=True)
class Counts:
    """Confusion-matrix counts for one item (paper) or a sum of items."""

    tp: int = 0
    fp: int = 0
    fn: int = 0
    tn: int = 0

    def __add__(self, other: Counts) -> Counts:
        return Counts(self.tp + other.tp, self.fp + other.fp, self.fn + other.fn, self.tn + other.tn)


def outcome(pred: bool, label: bool) -> Counts:
    """Counts for a single binary decision."""
    return Counts(tp=int(pred and label), fp=int(pred and not label),
                  fn=int(not pred and label), tn=int(not pred and not label))


def prf1(tp: int, fp: int, fn: int) -> tuple[float, float, float]:
    """Precision, recall, F1. An undefined ratio (0/0) is reported as 0.0."""
    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = 2 * precision * recall / (precision + recall) if (precision + recall) else 0.0
    return precision, recall, f1


def load_eval_set_or_exit(path: Path, builder: str) -> dict:
    """Load a label file, exiting with the scripts' usual message if it's
    missing or empty. `builder` names the script that creates it."""
    if not path.exists():
        print(f"{YELLOW}eval:{RESET} {path} not found -- run {builder} first.")
        sys.exit(1)
    eval_set = json.loads(path.read_text())
    if not eval_set:
        print(f"{YELLOW}eval:{RESET} {path} is empty -- label some papers first.")
        sys.exit(1)
    return eval_set


def truncate(s: str | None, n: int) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"
