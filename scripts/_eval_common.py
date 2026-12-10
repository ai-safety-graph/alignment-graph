"""
Shared helpers for the offline eval scripts (eval_filter.py,
eval_llm_classify.py). Stdlib only, so it can be imported and unit-tested
without the pipeline's heavy dependencies.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import subprocess
import sys
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from _labels import DEFAULT_POLICY, POLICIES, REPO_ROOT, LabelStoreError, load_set, set_path

RUN_LOG_PATH = Path("data/eval_runs.jsonl")
# 2: eval sets and gold labels come from the evals/ label store (_labels.py);
# adds gold_policy, label_sources, gold_sha, prompt_sha and per-paper
# predictions, and eval_set fingerprints the set file instead of a label file.
RUN_LOG_SCHEMA = 2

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


def paired_bootstrap_ci(pairs: list[tuple[Counts, Counts]], n: int = 1000, seed: int = 0,
                        alpha: float = 0.05) -> dict | None:
    """Percentile-bootstrap CI for the *change* in precision/recall/F1
    between two runs scored on the same papers, Δ = B − A. Each item is
    one paper's (A counts, B counts); a resample draws papers, keeping
    each paper's two outcomes together, so the CI reflects only how the
    runs differ, not which papers happened to be drawn.

    A resample in which a metric is undefined for either run is excluded
    for that metric and counted in `n_undefined`, as in bootstrap_ci.
    Returns None when n == 0 or there are no items.
    """
    if n <= 0 or not pairs:
        return None
    rng = random.Random(seed)
    k = len(pairs)
    samples: dict[str, list[float]] = {"p": [], "r": [], "f1": []}
    for _ in range(n):
        picks = [pairs[rng.randrange(k)] for _ in range(k)]
        ra = _ratios(sum((a for a, _ in picks), Counts()))
        rb = _ratios(sum((b for _, b in picks), Counts()))
        for metric in samples:
            if ra[metric] is not None and rb[metric] is not None:
                samples[metric].append(rb[metric] - ra[metric])
    out: dict = {"n": n, "seed": seed, "alpha": alpha, "n_undefined": {}}
    for metric, vals in samples.items():
        vals.sort()
        out[metric] = [_percentile(vals, alpha / 2), _percentile(vals, 1 - alpha / 2)] if vals else None
        out["n_undefined"][metric] = n - len(vals)
    return out


def mcnemar_exact(b: int, c: int) -> float:
    """Two-sided exact McNemar test on the discordant pairs of a paired
    comparison: b items changed one way, c the other. Under the null both
    directions are equally likely, so min(b, c) ~ Binomial(b + c, 1/2);
    the p-value doubles its lower tail, capped at 1. No discordant pairs
    gives 1.0."""
    if b < 0 or c < 0:
        raise ValueError("discordant counts must be >= 0")
    n = b + c
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, i) for i in range(min(b, c) + 1)) / 2**n
    return min(1.0, 2 * tail)


def cohen_kappa(pairs: list[tuple[bool, bool]]) -> float | None:
    """Cohen's kappa between two raters' binary labels, given as
    (rater 1, rater 2) pairs. None when it is undefined: no pairs, or both
    raters always give the same single label (expected agreement 1)."""
    n = len(pairs)
    if not n:
        return None
    observed = sum(a == b for a, b in pairs) / n
    p1 = sum(a for a, _ in pairs) / n
    p2 = sum(b for _, b in pairs) / n
    expected = p1 * p2 + (1 - p1) * (1 - p2)
    if expected == 1:
        return None
    return (observed - expected) / (1 - expected)


def flip_stats(verdicts: dict[str, list[bool]]) -> dict:
    """Run-to-run disagreement over papers' repeated relevance verdicts
    (aid -> [repeat 0, repeat 1, ...]). `flip_rate` is the share of papers
    whose repeats are not unanimous; `pair01` compares repeats 0 and 1
    only, the figure comparable to a single re-run. Papers with fewer
    than two verdicts are left out."""
    multi = {aid: v for aid, v in verdicts.items() if len(v) >= 2}
    split = sorted(aid for aid, v in multi.items() if len(set(v)) > 1)
    flips01 = sum(v[0] != v[1] for v in multi.values())
    n = len(multi)
    return {"n": n, "repeats": min((len(v) for v in multi.values()), default=0),
            "unanimous": n - len(split), "split": len(split), "split_aids": split,
            "flip_rate": len(split) / n if n else None,
            "pair01": {"flips": flips01, "rate": flips01 / n if n else None}}


def auroc(scores: list[float], labels: list[bool]) -> float | None:
    """Area under the ROC curve: the probability that a random positive
    scores above a random negative (ties count half). None if either
    class is empty."""
    pos = [s for s, y in zip(scores, labels, strict=True) if y]
    neg = [s for s, y in zip(scores, labels, strict=True) if not y]
    if not pos or not neg:
        return None
    wins = sum((p > q) + 0.5 * (p == q) for p in pos for q in neg)
    return wins / (len(pos) * len(neg))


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


_METRIC_NAMES = {"p": "precision", "r": "recall", "f1": "f1"}


def collapsed_metrics(ci: dict | None) -> dict[str, float]:
    """Metrics whose CI has zero width, mapped to the value it collapsed to.
    Every resample gave the same value, so the bootstrap has nothing to
    vary -- which is not the same as certainty."""
    if ci is None:
        return {}
    return {name: ci[key][0] for key, name in _METRIC_NAMES.items() if ci.get(key) and ci[key][0] == ci[key][1]}


def _collapse_reason(value: float) -> str:
    if value == 1.0:
        return "no errors of that kind in these papers"
    if value == 0.0:
        return "no correct hits in these papers"
    return "every resample gave the same value"


def ci_note_lines(ci: dict | None) -> list[str]:
    """Lines to print under a metrics line: the CI description, then one
    warning per value that intervals collapsed to (1.0, 0.0 or other)."""
    if ci is None:
        return []
    lines = [fmt_ci_note(ci)]
    by_value: dict[float, list[str]] = {}
    for name, value in collapsed_metrics(ci).items():
        by_value.setdefault(value, []).append(name)
    for value, names in by_value.items():
        noun, pron = ("CI has", "its") if len(names) == 1 else ("CIs have", "their")
        lines.append(f"{YELLOW}note:{RESET} {', '.join(names)} {noun} zero width at {value:.2f} "
                     f"({_collapse_reason(value)}), so the bootstrap can't show {pron} uncertainty "
                     f"(not the same as certain)")
    return lines


def add_gold_args(ap: argparse.ArgumentParser, default_set: str) -> None:
    """--set, --gold-policy and --rubric-sha, shared by the eval scripts."""
    ap.add_argument("--set", default=default_set,
                    help=f"Eval set name under evals/sets/, or a path to a set file (default: {default_set})")
    ap.add_argument("--gold-policy", choices=POLICIES, default=DEFAULT_POLICY,
                    help="Which labels count as gold; see evals/README.md (default: %(default)s)")
    ap.add_argument("--rubric-sha", default=None,
                    help="Count only LLM labels made under this rubric version (excludes legacy labels)")


def load_set_or_exit(name_or_path: str) -> tuple[dict, Path]:
    """Load an eval set from evals/sets (see _labels.py), exiting with a
    message if it's missing, malformed or empty. Returns (set, its path)."""
    path = set_path(name_or_path)
    try:
        eval_set = load_set(name_or_path)
    except (LabelStoreError, json.JSONDecodeError) as exc:
        print(f"{YELLOW}eval:{RESET} {exc}")
        sys.exit(1)
    if not eval_set["aids"]:
        print(f"{YELLOW}eval:{RESET} {path} lists no papers.")
        sys.exit(1)
    return eval_set, path


def fmt_tau(tau: float) -> str:
    """Threshold as text, at the sweep's 4-decimal precision but without a
    trailing zero: 0.9 -> "0.900", 0.9004 -> "0.9004". Used both for
    display and as the run-log key, so distinct taus never share a key."""
    s = f"{round(tau, 4):.4f}"
    return s[:-1] if s.endswith("0") else s


def non_negative_int(value: str) -> int:
    """argparse type for counts like --bootstrap, where 0 means off."""
    n = int(value)
    if n < 0:
        raise argparse.ArgumentTypeError(f"must be >= 0, got {n}")
    return n


def truncate(s: str | None, n: int) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


# --- run log -----------------------------------------------------------------


def git_info(cwd: Path | None = None) -> dict:
    """HEAD commit and whether tracked files have uncommitted changes.
    Both are None outside a git repo or if git isn't installed."""
    def run(*args: str) -> str | None:
        try:
            out = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return None
        return out.stdout if out.returncode == 0 else None

    sha = run("rev-parse", "HEAD")
    if sha is None:
        return {"sha": None, "dirty": None}
    status = run("status", "--porcelain", "--untracked-files=no")
    return {"sha": sha.strip(), "dirty": bool(status.strip()) if status is not None else None}


def file_fingerprint(path: Path) -> dict:
    data = Path(path).read_bytes()
    return {"path": str(path), "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}


def counts_dict(c: Counts) -> dict:
    return asdict(c)


def metrics_dict(c: Counts) -> dict:
    """Counts plus point-estimate P/R/F1, as logged."""
    p, r, f1 = prf1(c.tp, c.fp, c.fn)
    return {"p": p, "r": r, "f1": f1, **counts_dict(c)}


def _repo_relative(path: Path) -> str:
    """The path relative to the repo root if it's inside it, so run-log
    records compare across checkouts; otherwise as given."""
    try:
        return str(Path(path).resolve().relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def build_run_record(
    script: str,
    *,
    eval_set_path: Path,
    eval_set_name: str,
    n_papers: int,
    gold: dict,
    prompt_sha: str | None,
    predictions: dict,
    metrics: dict,
    ci: dict | None,
    misclassified: dict,
    extra: dict | None = None,
    git: dict | None = None,
    now: datetime | None = None,
) -> dict:
    """One run-log entry. `gold` is _labels.gold_fields(...): the gold
    policy, label-source counts and gold fingerprint per task. `prompt_sha`
    is the classifier prompt version scored (None where no prompt is
    involved). `predictions` holds each scored paper's prediction, for
    paired comparisons between runs. `git` and `now` are injectable for tests."""
    missing = {"gold_policy", "gold_rubric_sha", "label_sources", "gold_sha"} - set(gold)
    if missing:
        raise ValueError(f"gold is missing {sorted(missing)}")
    record = {
        "schema": RUN_LOG_SCHEMA,
        "ts": (now or datetime.now(UTC)).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "script": script,
        "git": git if git is not None else git_info(),
        "eval_set": {"name": eval_set_name, **file_fingerprint(eval_set_path),
                     "path": _repo_relative(eval_set_path), "n_papers": n_papers},
        **gold,
        "prompt_sha": prompt_sha,
        "predictions": predictions,
        "metrics": metrics,
        "ci": ci,
        "misclassified": misclassified,
    }
    for key, value in (extra or {}).items():
        if key in record:
            raise ValueError(f"extra key {key!r} would overwrite a core run-log field")
        record[key] = value
    return record


def append_run_log(record: dict, path: Path = RUN_LOG_PATH) -> Path:
    """Append `record` as one JSON line. Returns the path written."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n")
    return path
