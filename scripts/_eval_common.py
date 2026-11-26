"""
Shared helpers for the offline eval scripts (eval_filter.py,
eval_llm_classify.py). Stdlib only, so it can be imported and unit-tested
without the pipeline's heavy dependencies.
"""
from __future__ import annotations

import json
import math
import random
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


def _ratios(c: Counts) -> dict[str, float | None]:
    """Like prf1, but None where the metric is undefined (0/0). F1 is taken
    as 2tp / (2tp + fp + fn), so it's defined (as 0) even when precision
    isn't but there are missed positives -- the same value prf1 reports."""
    p = c.tp / (c.tp + c.fp) if (c.tp + c.fp) else None
    r = c.tp / (c.tp + c.fn) if (c.tp + c.fn) else None
    denom = 2 * c.tp + c.fp + c.fn
    f1 = 2 * c.tp / denom if denom else None
    return {"p": p, "r": r, "f1": f1}


def _percentile(sorted_vals: list[float], q: float) -> float:
    """Linear-interpolated percentile (same as numpy's default), q in [0, 1]."""
    pos = q * (len(sorted_vals) - 1)
    lo, hi = math.floor(pos), math.ceil(pos)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def bootstrap_ci(per_item: list[Counts], n: int = 1000, seed: int = 0, alpha: float = 0.05) -> dict | None:
    """Percentile-bootstrap CI for precision/recall/F1, resampling *items*
    (papers) with replacement. Each item's Counts may cover several
    decisions (e.g. all reviewed tags of one paper), so decisions from the
    same paper stay together.

    A resample in which a metric is undefined (e.g. no predicted positives
    -> precision 0/0) is excluded for that metric only, and counted in
    `n_undefined`; a metric undefined in every resample gets a None CI.
    Returns None when n == 0 or there are no items.
    """
    if n <= 0 or not per_item:
        return None
    rng = random.Random(seed)
    k = len(per_item)
    samples: dict[str, list[float]] = {"p": [], "r": [], "f1": []}
    for _ in range(n):
        total = sum((per_item[rng.randrange(k)] for _ in range(k)), Counts())
        for metric, value in _ratios(total).items():
            if value is not None:
                samples[metric].append(value)
    out: dict = {"n": n, "seed": seed, "alpha": alpha, "n_undefined": {}}
    for metric, vals in samples.items():
        vals.sort()
        out[metric] = [_percentile(vals, alpha / 2), _percentile(vals, 1 - alpha / 2)] if vals else None
        out["n_undefined"][metric] = n - len(vals)
    return out


def fmt_metric(name: str, value: float, ci: dict | None) -> str:
    """`precision=0.619 [0.42, 0.82]`, or without brackets if no CI."""
    if ci is None:
        return f"{name}={value:.3f}"
    bounds = ci.get({"precision": "p", "recall": "r"}.get(name, name))
    if bounds is None:
        return f"{name}={value:.3f} [n/a]"
    return f"{name}={value:.3f} [{bounds[0]:.2f}, {bounds[1]:.2f}]"


def fmt_ci_note(ci: dict | None) -> str:
    """Trailing note describing the CI, plus any excluded resamples."""
    if ci is None:
        return ""
    undefined = {m: c for m, c in ci["n_undefined"].items() if c}
    extra = ""
    if undefined:
        extra = "; undefined in " + ", ".join(f"{c} {m}" for m, c in undefined.items()) + " resamples (excluded)"
    return f"{int((1 - ci['alpha']) * 100)}% CI, {ci['n']} paper-bootstrap resamples, seed={ci['seed']}{extra}"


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
