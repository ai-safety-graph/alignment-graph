#!/usr/bin/env python3
"""
Compare two classifier runs on the SAME eval set, paired paper by paper,
and set the difference against the noise floor (the same prompt compared
with itself). Replaces the ad hoc data/prompt_compare/compare.py and
analyze.py. Sets are never pooled: both arms must come from one set.

An arm (A, B, and the two --noise arms) is one of:

    run:<line|ts>        a schema-2+ eval_llm_classify record in the run log,
                         by 0-based line number or exact ts (see --list)
    cache:<repeat>       repeat R of the cached predictions (_llm_cache.py)
                         for --model / --prompt-sha
    policy:<name>        an ask-twice policy over the cached repeats:
                           single     repeat 0
                           agree2     relevant only if repeats 0 and 1 both say so
                           majority3  majority of repeats 0, 1, 2
                           review2    repeats 0 and 1 agree -> that verdict;
                                      they disagree -> needs_review. Scored with
                                      the queue resolved by gold (a perfect
                                      reviewer), with all-reject and all-accept
                                      bounds alongside
    ab:<stored|old|new>  the 2026-12-07 prompt A/B file (--ab-file): stored
                         production verdicts (relevant by construction:
                         the A/B sampled stored-relevant papers), the old
                         prompt re-run, the new prompt. Its prompt_sha was
                         never recorded.

Reported, over the papers both arms scored:
  - verdict transitions and the flip rate (no gold needed);
  - an exact McNemar test on correctness against gold (b = A right and B
    wrong, c = A wrong and B right), plus one on the verdict flips;
  - each arm's relevance P/R/F1 and the paired-bootstrap 95% CI of the
    change B − A;
  - the same for the noise pair, and whether the change stands out: a
    metric stands out when its Δ CI excludes 0 and |Δ| exceeds the noise
    pair's whole Δ CI.

With no --noise, the noise floor is cache:0 vs cache:1 of --model /
--prompt-sha, on the papers the main comparison paired, when the cache
holds both repeats and arms A and B use that model and prompt. Gold comes from the label store under
--gold-policy, resolved now, so both arms are scored against the same
labels; against LLM gold the metrics are agreement with the judge, not
accuracy.

Two prompt variants run live (--live REF_A REF_B): each REF is a git ref
or `worktree`. The classifier module src/aisafety_pipeline/llm_classify.py
is loaded as it is at that ref (the rest of the package, e.g. the taxonomy,
comes from the working tree), and its prompt version is the sha of the
prompt it actually builds. Papers are classified through the prediction
cache, so only misses call the API; --dry-run prints the misses and the
estimated cost and calls nothing. Arms are repeat 0 of each variant, and
the noise floor is variant A's repeats 0 and 1 when --repeats >= 2. Two
refs with the same prompt compare repeat 0 with repeat 1.

Usage:
    python scripts/compare_runs.py --list
    python scripts/compare_runs.py --set random-relevant-v1 run:6 run:9
    python scripts/compare_runs.py --set random-relevant-v1 ab:stored ab:old --noise ab:new run:9
    python scripts/compare_runs.py --set borderline-v1 policy:single policy:review2
    python scripts/compare_runs.py --set borderline-v1 --live main worktree --repeats 2 --dry-run
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import re
import subprocess
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from _eval_common import (
    BLUE,
    GREEN,
    RESET,
    RUN_LOG_PATH,
    YELLOW,
    Counts,
    _ratios,
    add_gold_args,
    file_fingerprint,
    fmt_ci_note,
    load_set_or_exit,
    mcnemar_exact,
    non_negative_int,
    outcome,
    paired_bootstrap_ci,
)
from _labels import REPO_ROOT, ResolvedSet, load_annotations, resolve_set
from _llm_cache import EST_USD_PER_CALL, LlmCache, classify_with_cache, count_misses

CLASSIFIER_PATH = "src/aisafety_pipeline/llm_classify.py"
AB_FILE = REPO_ROOT / "data" / "prompt_compare" / "2026-12-07-reason-first.jsonl"
POLICIES = {"single": 1, "agree2": 2, "majority3": 3, "review2": 2}  # name -> repeats needed
ALPHA = 0.05


class CompareError(ValueError):
    pass


@dataclass
class Arm:
    label: str
    verdicts: dict[str, bool]  # aid -> relevant, for the papers this arm decided
    needs_review: list[str] = field(default_factory=list)
    meta: dict = field(default_factory=dict)

    def describe(self) -> str:
        bits = [f"{k}={v}" for k, v in self.meta.items() if v not in (None, [], {})]
        review = f", {len(self.needs_review)} needs_review" if self.needs_review else ""
        return f"{self.label}: {len(self.verdicts)} decided{review}" + (f" ({', '.join(bits)})" if bits else "")


# --- arms ------------------------------------------------------------------------


def load_run_log(path: Path) -> list[dict | None]:
    """Run-log records by 0-based line number (blank lines -> None)."""
    return [json.loads(line) if line.strip() else None
            for line in Path(path).read_text(encoding="utf-8").splitlines()]


def find_run(records: list[dict | None], ref: str) -> dict:
    if ref.isdigit():
        i = int(ref)
        if i >= len(records) or records[i] is None:
            raise CompareError(f"run:{ref}: no record on line {i} of the run log")
        return records[i]
    hits = [r for r in records if r and r.get("ts") == ref]
    if len(hits) != 1:
        raise CompareError(f"run:{ref}: {len(hits)} records have this ts; use a line number (see --list)")
    return hits[0]


def arm_from_record(record: dict, *, set_name: str, set_sha: str, label: str) -> Arm:
    """An arm from a run-log record, refusing anything that can't be
    paired honestly on this set."""
    if record.get("schema", 1) < 2:
        raise CompareError(f"{label}: schema {record.get('schema', 1)} record has no per-paper predictions "
                           "(only schema >= 2 can be compared)")
    if record.get("script") != "eval_llm_classify":
        raise CompareError(f"{label}: is a {record.get('script')!r} run, not eval_llm_classify")
    rec_set = record.get("eval_set") or {}
    if rec_set.get("name") != set_name:
        raise CompareError(f"{label}: scored set {rec_set.get('name')!r}, not {set_name!r} (sets are never pooled)")
    if rec_set.get("sha256") != set_sha:
        raise CompareError(f"{label}: set {set_name!r} has changed since this run (sha256 differs)")
    return Arm(label, {aid: bool(p["relevant"]) for aid, p in record["predictions"].items()},
               meta={"ts": record.get("ts"), "mode": record.get("mode", "live"),
                     "prompt_sha": record.get("prompt_sha"), "model": record.get("model"),
                     "limit": record.get("limit")})


def apply_policy(policy: str, votes: list[bool]) -> bool | None:
    """One paper's decision under an ask-twice policy, from its repeat
    verdicts in order; None means needs_review."""
    need = POLICIES[policy]
    if len(votes) < need:
        raise CompareError(f"policy {policy} needs {need} repeats, got {len(votes)}")
    v = votes[:need]
    if policy == "single":
        return v[0]
    if policy == "agree2":
        return v[0] and v[1]
    if policy == "majority3":
        return sum(v) >= 2
    return v[0] if v[0] == v[1] else None  # review2


def arm_from_cache(cache: LlmCache, aids: list[str], *, model: str, sha: str, label: str,
                   repeat: int | None = None, policy: str | None = None) -> Arm:
    """An arm from cached predictions: one repeat, or a policy over the
    first repeats. Papers without enough cached repeats are left out and
    counted in meta['missing']."""
    if (repeat is None) == (policy is None):
        raise ValueError("give exactly one of repeat, policy")
    if policy is not None and policy not in POLICIES:
        raise CompareError(f"unknown policy {policy!r}; choose from {', '.join(POLICIES)}")
    verdicts: dict[str, bool] = {}
    review: list[str] = []
    missing = 0
    for aid in aids:
        if repeat is not None:
            pred = cache.get(model, sha, aid, repeat)
            if pred is None:
                missing += 1
            else:
                verdicts[aid] = bool(pred["relevant"])
            continue
        votes = [bool(p["relevant"]) for p in cache.repeats(model, sha, aid)]
        if len(votes) < POLICIES[policy]:
            missing += 1
            continue
        decision = apply_policy(policy, votes)
        if decision is None:
            review.append(aid)
        else:
            verdicts[aid] = decision
    return Arm(label, verdicts, review, meta={"model": model, "prompt_sha": sha, "missing": missing})


def arm_from_ab(path: Path, which: str, aids: list[str], *, label: str) -> Arm:
    """An arm from the prompt A/B file. `stored` is True for every row:
    the A/B sampled only papers production had stored as relevant."""
    if which not in ("stored", "old", "new"):
        raise CompareError(f"{label}: choose ab:stored, ab:old or ab:new")
    if not Path(path).exists():
        raise CompareError(f"{label}: A/B file {path} not found")
    keep = set(aids)
    verdicts: dict[str, bool] = {}
    errors = 0
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row["id"] not in keep:
            continue
        if which == "stored":
            verdicts[row["id"]] = True
        elif "error" in row[which]:
            errors += 1
        else:
            verdicts[row["id"]] = bool(row[which]["relevant"])
    return Arm(label, verdicts, meta={"source": Path(path).name, "prompt_sha": "unrecorded", "errors": errors})


def build_arm(spec: str, *, set_name: str, set_sha: str, aids: list[str], records, cache: LlmCache,
              model: str | None, sha: str | None, ab_file: Path) -> Arm:
    kind, _, arg = spec.partition(":")
    if not arg:
        raise CompareError(f"bad arm {spec!r}: expected kind:arg (run:9, cache:0, policy:agree2, ab:old)")
    if kind == "run":
        return arm_from_record(find_run(records, arg), set_name=set_name, set_sha=set_sha, label=spec)
    if kind == "ab":
        return arm_from_ab(ab_file, arg, aids, label=spec)
    if kind in ("cache", "policy"):
        if model is None or sha is None:
            raise CompareError(f"{spec}: needs --model and --prompt-sha")
        if kind == "cache":
            if not arg.isdigit():
                raise CompareError(f"{spec}: cache:<repeat> takes a repeat number")
            return arm_from_cache(cache, aids, model=model, sha=sha, label=spec, repeat=int(arg))
        return arm_from_cache(cache, aids, model=model, sha=sha, label=spec, policy=arg)
    raise CompareError(f"bad arm {spec!r}: kind must be run, cache, policy or ab")


# --- live prompt variants -------------------------------------------------------


def load_variant(ref: str, repo: Path = REPO_ROOT):
    """The classifier module as it is at git `ref` (`worktree` = the file
    on disk). Loaded inside the aisafety_pipeline package so its relative
    imports resolve (to the working tree's config, db and taxonomy)."""
    if ref == "worktree":
        from aisafety_pipeline import llm_classify
        return llm_classify
    out = subprocess.run(["git", "show", f"{ref}:{CLASSIFIER_PATH}"], cwd=repo, capture_output=True, text=True)
    if out.returncode != 0:
        raise CompareError(f"--live {ref}: git show failed: {out.stderr.strip()}")
    name = "aisafety_pipeline._llm_variant_" + re.sub(r"\W", "_", ref)
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(out.stdout)
    try:
        spec = importlib.util.spec_from_file_location(name, f.name)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    finally:
        Path(f.name).unlink(missing_ok=True)
    return module


def variant_sha(module) -> str:
    """The prompt version a variant actually sends, computed with today's
    prompt_sha() so refs from before PROMPT_SHA existed get one too. Like
    PROMPT_SHA it covers the system prompt and response schema only: a
    ref that changes just the user message or request parameters gets the
    same sha, and is treated as the same prompt."""
    from aisafety_pipeline.llm_classify import prompt_sha
    return prompt_sha(module.SYSTEM_PROMPT, module._RESPONSE_JSON_SCHEMA)


def live_plan(cache: LlmCache, aids: list[str], variants: list[tuple[str, str]], *, model: str,
              repeats: int) -> list[tuple[str, str, int]]:
    """(ref, sha, cache misses) for each distinct prompt, in order."""
    seen: dict[str, str] = {}
    for ref, sha in variants:
        seen.setdefault(sha, ref)
    return [(ref, sha, count_misses(cache, aids, model=model, sha=sha, repeats=repeats)) for sha, ref in seen.items()]


def fetch_texts(db: str | None, aids: list[str]) -> dict[str, tuple[str, str]]:
    from aisafety_pipeline.db import connect
    conn = connect(db)
    try:
        rows = conn.execute("SELECT id, title, summary FROM papers WHERE id = ANY(%s)", (aids,)).fetchall()
    finally:
        conn.close()
    return {r["id"]: (r["title"], r["summary"] or "") for r in rows}


def decided(arm: Arm) -> set[str]:
    """The papers an arm gave a verdict on or queued for review."""
    return set(arm.verdicts) | set(arm.needs_review)


def mixed_gold_message(rs: ResolvedSet) -> str:
    """Why a comparison over human and LLM gold at once is refused: a paired
    test would blend accuracy with agreement-with-the-judge."""
    n = {k: len(v) for k, v in rs.tier_aids().items()}
    return (f"the gold of the compared papers mixes {n['human']} human and {n['llm']} LLM labels. "
            "Compare on one kind at a time: --gold-policy human-only, or llm-only.")


def run_live(args, cache: LlmCache, aids: list[str]) -> tuple[Arm, Arm, tuple[Arm, Arm] | None] | None:
    """Classify both variants through the cache (only misses cost) and
    return (A, B, noise arms). None after a --dry-run."""
    ref_a, ref_b = args.live
    mods = {ref: load_variant(ref) for ref in dict.fromkeys(args.live)}
    sha_a, sha_b = variant_sha(mods[ref_a]), variant_sha(mods[ref_b])
    repeats = max(args.repeats, 2) if sha_a == sha_b else args.repeats
    if sha_a == sha_b and args.repeats < 2:
        print(f"{BLUE}compare:{RESET} {ref_a} and {ref_b} send the same prompt ({sha_a}): "
              "comparing its repeat 0 with repeat 1 (--repeats raised to 2)")
    plan = live_plan(cache, aids, [(ref_a, sha_a), (ref_b, sha_b)], model=args.model, repeats=repeats)
    total = sum(m for _, _, m in plan)
    for ref, sha, misses in plan:
        print(f"{BLUE}compare:{RESET} {ref} -> prompt_sha {sha}: {len(aids) * repeats - misses} cache hits, "
              f"{misses} API calls")
    print(f"{BLUE}compare:{RESET} {total} API calls in all, est ~${total * EST_USD_PER_CALL:.2f} (model {args.model})")
    if args.dry_run:
        return None
    if total:
        texts = fetch_texts(args.db, aids)
        missing = [x for x in aids if x not in texts]
        if missing:
            print(f"{YELLOW}compare:{RESET} {len(missing)} set paper(s) no longer in `papers`, skipping them.")
        for ref, sha, misses in plan:
            if not misses:
                continue
            mod = mods[ref]

            def classify(title, abstract, mod=mod):
                c, u = mod.classify_paper(title, abstract, model=args.model)
                return ({"relevant": c.relevant, "tags": c.tags, "confidence": c.confidence, "reason": c.reason},
                        {"prompt": u.prompt_tokens, "cached": u.cached_tokens, "completion": u.completion_tokens})

            run = classify_with_cache(
                cache, [x for x in aids if x in texts], texts, model=args.model, sha=sha, repeats=repeats,
                classify=classify, on_error=lambda aid, exc: print(f"{YELLOW}compare:{RESET} error on {aid}: {exc}"))
            print(f"{GREEN}compare:{RESET} {ref}: {run.api_calls} API calls, {run.hits} cache hits, "
                  f"{len(run.errors)} errors")

    def arm(ref, sha, r):
        return arm_from_cache(cache, aids, model=args.model, sha=sha, label=f"{ref} ({sha}) r{r}", repeat=r)

    a = arm(ref_a, sha_a, 0)
    b = arm(ref_b, sha_b, 1 if sha_a == sha_b else 0)
    noise = (arm(ref_a, sha_a, 0), arm(ref_a, sha_a, 1)) if repeats >= 2 and sha_a != sha_b else None
    return a, b, noise


# --- comparison ------------------------------------------------------------------


def compare(a: Arm, b: Arm, gold: dict[str, bool], *, n_boot: int = 1000, seed: int = 0) -> dict:
    """The paired comparison of two arms. `gold` maps aid -> gold relevance
    (scorable papers only). Pure, so it can be unit-tested."""
    common = sorted(set(a.verdicts) & set(b.verdicts))
    trans = Counter((a.verdicts[x], b.verdicts[x]) for x in common)
    flips = trans[(True, False)] + trans[(False, True)]
    scored = [x for x in common if x in gold]
    pairs = [(outcome(a.verdicts[x], gold[x]), outcome(b.verdicts[x], gold[x])) for x in scored]
    a_right = [a.verdicts[x] == gold[x] for x in scored]
    b_right = [b.verdicts[x] == gold[x] for x in scored]
    worse = sum(ar and not br for ar, br in zip(a_right, b_right, strict=True))
    better = sum(br and not ar for ar, br in zip(a_right, b_right, strict=True))
    ca = sum((p for p, _ in pairs), Counts())
    cb = sum((q for _, q in pairs), Counts())
    ma, mb = _ratios(ca), _ratios(cb)
    out = {
        "n_common": len(common),
        "only_a": len(set(a.verdicts) - set(b.verdicts)),
        "only_b": len(set(b.verdicts) - set(a.verdicts)),
        "transitions": {"TT": trans[(True, True)], "TF": trans[(True, False)],
                        "FT": trans[(False, True)], "FF": trans[(False, False)]},
        "flips": flips,
        "flip_rate": flips / len(common) if common else None,
        "verdict_mcnemar_p": mcnemar_exact(trans[(True, False)], trans[(False, True)]),
        "n_scored": len(scored),
        "correctness": {"a_right_b_wrong": worse, "a_wrong_b_right": better,
                        "mcnemar_p": mcnemar_exact(worse, better)},
        "a": {"counts": ca, **ma},
        "b": {"counts": cb, **mb},
        # None where either arm's metric is undefined (0/0), never a fake 0.
        "delta": {m: (mb[m] - ma[m] if ma[m] is not None and mb[m] is not None else None) for m in ma},
        "ci": paired_bootstrap_ci(pairs, n=n_boot, seed=seed, alpha=ALPHA),
        "review": {},
    }
    for side, arm in (("a", a), ("b", b)):
        if arm.needs_review:
            q = arm.needs_review
            decided = len(set(arm.verdicts) - set(q))
            out["review"][side] = {"n": len(q), "coverage": decided / (decided + len(q)),
                                   "resolution": arm.meta.get("review_resolution"),
                                   "gold_relevant": sum(1 for x in q if gold.get(x) is True),
                                   "gold_not_relevant": sum(1 for x in q if gold.get(x) is False),
                                   "no_gold": sum(1 for x in q if x not in gold)}
    return out


def resolve_review(arm: Arm, gold: dict[str, bool], how: str) -> Arm:
    """The arm with its needs_review papers decided: `oracle` by gold (a
    perfect human reviewer; papers without gold stay out), `reject` all
    not relevant, `accept` all relevant. Decided papers keep their verdict.
    Without this, pairing a review policy with another arm covers only
    the papers it decided, where review2 equals repeat 0 by definition."""
    if how not in ("oracle", "reject", "accept"):
        raise ValueError(how)
    filled = dict(arm.verdicts)
    for x in arm.needs_review:
        if how == "oracle":
            if x in gold:
                filled[x] = gold[x]
        else:
            filled[x] = how == "accept"
    return Arm(f"{arm.label}[queue:{how}]", filled, list(arm.needs_review),
               {**arm.meta, "review_resolution": how})


def _signed(x: float | None) -> str:
    return "n/a" if x is None else f"{x:+.3f}"


def _val(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.3f}"


def _ci(bounds) -> str:
    return "[n/a]" if bounds is None else f"[{bounds[0]:+.3f}, {bounds[1]:+.3f}]"


def print_report(a: Arm, b: Arm, rep: dict, *, title: str) -> None:
    print(f"\n{BLUE}== {title}: {a.label} -> {b.label}{RESET}")
    print(f"  A  {a.describe()}")
    print(f"  B  {b.describe()}")
    extra = f" (only in A: {rep['only_a']}, only in B: {rep['only_b']})" if rep["only_a"] or rep["only_b"] else ""
    print(f"  paired papers: {rep['n_common']}{extra}; with gold: {rep['n_scored']}")
    t = rep["transitions"]
    fr = "n/a" if rep["flip_rate"] is None else f"{rep['flip_rate']:.1%}"
    print(f"  verdicts A->B: rel->rel {t['TT']}, rel->not {t['TF']}, not->rel {t['FT']}, not->not {t['FF']}; "
          f"flips {rep['flips']} = {fr} (McNemar on flips p={rep['verdict_mcnemar_p']:.3f})")
    c = rep["correctness"]
    print(f"  vs gold: A right/B wrong {c['a_right_b_wrong']}, A wrong/B right {c['a_wrong_b_right']}; "
          f"exact McNemar p={c['mcnemar_p']:.3f}")
    for side in ("a", "b"):
        m = rep[side]
        k = m["counts"]
        print(f"  {side.upper()}  precision={_val(m['p'])} recall={_val(m['r'])} f1={_val(m['f1'])}  "
              f"(tp={k.tp} fp={k.fp} fn={k.fn} tn={k.tn})")
    ci = rep["ci"] or {}
    names = {"p": "precision", "r": "recall", "f1": "f1"}
    print("  Δ  " + "  ".join(f"{names[m]} {_signed(rep['delta'][m])} {_ci(ci.get(m))}" for m in names))
    if rep["ci"]:
        print(f"     {fmt_ci_note(rep['ci']).replace('paper-bootstrap', 'paired paper-bootstrap')}")
    for side, rv in rep["review"].items():
        print(f"  {YELLOW}needs_review ({side.upper()}){RESET}: {rv['n']} papers, coverage {rv['coverage']:.1%}; "
              f"gold relevant {rv['gold_relevant']}, not relevant {rv['gold_not_relevant']}, "
              f"no gold {rv['no_gold']}; queue resolved as {rv['resolution']!r} above.")


def verdict_lines(rep: dict, noise: dict | None) -> list[str]:
    """One line per metric saying whether the change stands out."""
    lines = []
    sig = rep["correctness"]["mcnemar_p"] < ALPHA
    lines.append(f"correctness McNemar p={rep['correctness']['mcnemar_p']:.3f}: "
                 + ("significant at 0.05" if sig else "not significant at 0.05"))
    ci = rep["ci"] or {}
    for m, name in (("p", "precision"), ("r", "recall"), ("f1", "f1")):
        bounds = ci.get(m)
        delta = rep["delta"][m]
        excl = bounds is not None and delta is not None and (bounds[0] > 0 or bounds[1] < 0)
        floor, call = "", "CI excludes 0" if excl else "not distinguishable from 0"
        if noise is not None:
            nb = (noise["ci"] or {}).get(m)
            floor = f"; noise floor Δ {_signed(noise['delta'][m])} {_ci(nb)}"
            if excl and nb is not None:
                reach = max(abs(nb[0]), abs(nb[1]))
                call = ("CI excludes 0 and stands out from the noise floor" if abs(delta) > reach
                        else "CI excludes 0, but within the noise floor's range: treat as noise")
        lines.append(f"Δ {name} {_signed(delta)} {_ci(bounds)}{floor} -> {call}")
    if noise is not None and rep["flip_rate"] is not None and noise["flip_rate"] is not None:
        lines.append(f"flip rate {rep['flip_rate']:.1%} vs noise floor {noise['flip_rate']:.1%}")
    return lines


def default_noise(a: Arm, b: Arm, cache: LlmCache, aids: list[str], *, model: str,
                  sha: str) -> tuple[Arm, Arm] | None:
    """cache:0 vs cache:1 of (model, sha), restricted to the papers A and B
    both decided, so the floor is measured on the same papers. None unless
    both arms come from that model and prompt (an A/B arm, whose prompt is
    unrecorded, never qualifies) and every paired paper has both repeats."""
    for arm in (a, b):
        if arm.meta.get("model") != model or arm.meta.get("prompt_sha") != sha:
            return None
    # Count a review policy's queue as scored: those are exactly the papers
    # whose repeats disagree, so leaving them out would zero the floor.
    common = sorted((set(a.verdicts) | set(a.needs_review)) & (set(b.verdicts) | set(b.needs_review)))
    c0, c1 = (arm_from_cache(cache, common, model=model, sha=sha, label=f"cache:{r}", repeat=r) for r in (0, 1))
    if not common or c0.meta["missing"] or c1.meta["missing"]:
        return None
    return c0, c1


def is_stored(arm: Arm) -> bool:
    return arm.label == "ab:stored" or arm.meta.get("mode") == "stored"


def selection_warning(arms: list[Arm], sampling_frame: str) -> str | None:
    """A stored-verdict arm on a set drawn by its stored verdict is not a
    fair baseline: the set was selected on that verdict, so any fresh run
    regresses toward the mean (on random-relevant-v1 a re-run can only
    flip papers to not relevant). Compare two fresh runs instead."""
    stored = [a.label for a in arms if is_stored(a)]
    if stored and "llm_relevant" in sampling_frame:
        return (f"{', '.join(stored)} is the stored verdict this set was sampled on, so a fresh run looks "
                "different from it even with no change (selection, regression to the mean). Flip rates and "
                "deltas against it overstate both noise and gains; compare two fresh runs.")
    return None


def list_runs(records: list[dict | None]) -> None:
    print(f"{'line':>4}  {'ts':<20}  {'set':<20}  {'mode':<6}  {'prompt_sha':<12}  {'n':>4}  limit")
    for i, r in enumerate(records):
        if not r or r.get("schema", 1) < 2 or r.get("script") != "eval_llm_classify":
            continue
        print(f"{i:>4}  {r['ts']:<20}  {r['eval_set']['name']:<20}  {r.get('mode', 'live'):<6}  "
              f"{str(r.get('prompt_sha')):<12}  {len(r['predictions']):>4}  {r.get('limit')}")


def gold_warnings(arms: list[Arm], records, rel_gold: ResolvedSet, args) -> list[str]:
    """Warn when a run arm was logged against different gold than now."""
    out = []
    for arm in arms:
        if not arm.label.startswith("run:"):
            continue
        rec = find_run(records, arm.label[4:])
        if rec.get("gold_policy") != args.gold_policy or rec.get("gold_rubric_sha") != args.rubric_sha:
            continue
        logged = (rec.get("gold_sha") or {}).get("relevant")
        if logged and logged != rel_gold.restrict(rec["predictions"]).fingerprint():
            out.append(f"{arm.label}: relevance gold has changed since this run; both arms are scored "
                       "against today's gold")
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("a", nargs="?", help="Arm A (the baseline)")
    ap.add_argument("b", nargs="?", help="Arm B (the change)")
    ap.add_argument("--noise", nargs=2, metavar=("C", "D"), help="Two arms of one prompt: the noise floor")
    ap.add_argument("--list", action="store_true", help="List the run-log records that can be compared")
    ap.add_argument("--log", type=Path, default=RUN_LOG_PATH, help="Run log (default: %(default)s)")
    ap.add_argument("--model", default=None, help="Model of cache:/policy: arms (default: config.LLM_MODEL)")
    ap.add_argument("--prompt-sha", default=None,
                    help="Prompt version of cache:/policy: arms (default: the current PROMPT_SHA)")
    ap.add_argument("--ab-file", type=Path, default=AB_FILE, help="A/B file for ab: arms (default: %(default)s)")
    ap.add_argument("--live", nargs=2, metavar=("REF_A", "REF_B"),
                    help="Run two prompt variants (git refs, or `worktree`) live on the set, through the cache")
    ap.add_argument("--repeats", type=int, default=1, help="With --live: repeats per variant (2+ gives a noise floor)")
    ap.add_argument("--dry-run", action="store_true", help="With --live: print cache misses and cost, call nothing")
    ap.add_argument("--db", default=None, help="With --live: PostgreSQL DSN for paper text (default: $DATABASE_URL)")
    ap.add_argument("--bootstrap", type=non_negative_int, default=1000, metavar="N",
                    help="Paired bootstrap resamples (0 = off)")
    ap.add_argument("--bootstrap-seed", type=int, default=0)
    add_gold_args(ap, "random-relevant-v1")
    args = ap.parse_args(argv)

    records = load_run_log(args.log) if args.log.exists() else []
    if args.list:
        list_runs(records)
        return 0
    if args.live and (args.a or args.b):
        ap.error("--live replaces the arms A and B")
    if not args.live and not (args.a and args.b):
        ap.error("give two arms A and B, --live REF_A REF_B, or --list")
    if args.repeats < 1:
        ap.error("--repeats must be >= 1")

    specs = [s for s in (args.a, args.b, *(args.noise or [])) if s]
    if args.live or any(s.split(":", 1)[0] in ("cache", "policy") for s in specs) or not args.noise:
        if args.model is None:
            from aisafety_pipeline import config
            args.model = config.LLM_MODEL
        if args.prompt_sha is None:
            from aisafety_pipeline.llm_classify import PROMPT_SHA
            args.prompt_sha = PROMPT_SHA

    eval_set, eval_path = load_set_or_exit(args.set)
    set_name, set_sha, aids = eval_set["name"], file_fingerprint(eval_path)["sha256"], eval_set["aids"]
    rel_gold = resolve_set(aids, load_annotations(), "relevant", args.gold_policy, rubric_sha=args.rubric_sha)
    gold = {aid: g.value for aid, g in rel_gold.gold.items()}
    print(f"{BLUE}compare:{RESET} set {set_name!r}, {rel_gold.header()}")

    cache = LlmCache()
    kw = {"set_name": set_name, "set_sha": set_sha, "aids": aids, "records": records, "cache": cache,
          "model": args.model, "sha": args.prompt_sha, "ab_file": args.ab_file}
    try:
        if args.live and rel_gold.mixed:
            raise CompareError(mixed_gold_message(rel_gold))  # --live scores the whole set: refuse before paying
        if args.live:
            live = run_live(args, cache, aids)
            if live is None:
                return 0
            a, b, live_noise = live
        else:
            a, b = build_arm(args.a, **kw), build_arm(args.b, **kw)
        if args.noise:
            noise_arms = (build_arm(args.noise[0], **kw), build_arm(args.noise[1], **kw))
        elif args.live:
            noise_arms = live_noise
        else:
            noise_arms = default_noise(a, b, cache, aids, model=args.model, sha=args.prompt_sha)
        # Only the papers a pair of arms both decided are compared, so the
        # gold of each pair (comparison and noise floor, which the verdict
        # weighs against each other) must be of one kind, and the same kind.
        pairs = [(a, b), *([noise_arms] if noise_arms else [])]
        scored = [rel_gold.restrict(decided(x) & decided(y)) for x, y in pairs]
        both = rel_gold.restrict(set().union(*(set(rs.gold) for rs in scored)))
        if both.mixed:
            raise CompareError(mixed_gold_message(both))
        warnings = gold_warnings([a, b, *(noise_arms or ())], records, rel_gold, args)
    except CompareError as exc:
        print(f"{YELLOW}compare:{RESET} {exc}")
        return 1
    if both.judge_note():  # on the papers actually compared
        print(f"{BLUE}compare:{RESET} metrics below are {both.judge_note()}")
    elif both.gold:
        print(f"{BLUE}compare:{RESET} metrics below are on human gold")
    sel = selection_warning([a, b, *(noise_arms or ())], str(eval_set.get("sampling_frame", "")))
    for w in [*warnings, *([sel] if sel else [])]:
        print(f"{YELLOW}compare:{RESET} {w}")

    boot = {"n_boot": args.bootstrap, "seed": args.bootstrap_seed}
    bounds_views = []
    if a.needs_review or b.needs_review:
        print(f"{BLUE}compare:{RESET} needs_review papers are scored as a perfect reviewer would decide them "
              "(by gold); the all-reject and all-accept bounds follow the verdict.")
        bounds_views = [(how, compare(resolve_review(a, gold, how) if a.needs_review else a,
                                      resolve_review(b, gold, how) if b.needs_review else b, gold, **boot))
                        for how in ("reject", "accept")]
        a = resolve_review(a, gold, "oracle") if a.needs_review else a
        b = resolve_review(b, gold, "oracle") if b.needs_review else b
    rep = compare(a, b, gold, **boot)
    if rep["n_common"] == 0:
        print(f"{YELLOW}compare:{RESET} the two arms share no papers on this set.")
        return 1
    print_report(a, b, rep, title="comparison")
    noise = None
    if noise_arms:
        noise = compare(*noise_arms, gold, **boot)
        print_report(*noise_arms, noise, title="noise floor (same prompt vs itself)")
    else:
        if args.live and a.meta.get("prompt_sha") == b.meta.get("prompt_sha"):
            print(f"\n{BLUE}compare:{RESET} both refs send the same prompt, so the comparison above is itself "
                  "its noise floor.")
        else:
            print(f"\n{YELLOW}compare:{RESET} no noise floor: pass --noise C D, or cache two repeats for this set.")
    print(f"\n{GREEN}verdict{RESET}")
    for line in verdict_lines(rep, noise):
        print(f"  {line}")
    for how, view in bounds_views:
        ci = view["ci"] or {}
        print(f"  if the queue were all {how}ed: " + "  ".join(
            f"{n} {_signed(view['delta'][m])} {_ci(ci.get(m))}"
            for m, n in (("p", "Δ precision"), ("r", "Δ recall"), ("f1", "Δ f1"))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
