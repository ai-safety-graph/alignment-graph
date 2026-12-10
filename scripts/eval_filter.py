#!/usr/bin/env python3
"""
Score the stage-2 centroid filter against the relevance labels of an eval
set in evals/ (default: relevance-v1; see evals/README.md), sweeping tau (raw cosine similarity to the
seed centroid) so its precision/recall trade-off can be checked before
changing STAGE2_CENTROID_TAU, instead of by eyeballing `filter` output.

Usage:
    python scripts/eval_filter.py
    python scripts/eval_filter.py --seeds seeds.txt
    python scripts/eval_filter.py --sweep=0.80:0.98:0.01
    python scripts/eval_filter.py --at 0.90   # also list errors at tau=0.90
    python scripts/eval_filter.py --bootstrap 0   # skip confidence intervals
    python scripts/eval_filter.py --no-log        # don't append to data/eval_runs.jsonl
    python scripts/eval_filter.py --set llm-v1 --gold-policy human-only

Gold labels are resolved from evals/labels/annotations.jsonl under
--gold-policy; the header says how many came from humans, LLM judges or
the legacy migration, and how many were contested (left out). Against LLM
labels the metrics measure agreement with that judge, not accuracy.

Confidence intervals are a percentile bootstrap over the labeled papers.
They show how much the numbers could move with a different sample of
papers, but not the optimism of picking the best tau on that same sample.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import sys
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent.parent / ".env", override=False)
except ImportError:
    pass

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from _eval_common import (  # noqa: E402
    BLUE,
    GREEN,
    RESET,
    RUN_LOG_PATH,
    YELLOW,
    Counts,
    add_gold_args,
    append_run_log,
    bootstrap_ci,
    build_run_record,
    ci_note_lines,
    file_fingerprint,
    fmt_metric,
    fmt_tau,
    load_set_or_exit,
    metrics_dict,
    non_negative_int,
    outcome,
    prf1,
    truncate,
)
from _labels import gold_fields, load_annotations, resolve_set  # noqa: E402

from aisafety_pipeline.db import connect  # noqa: E402
from aisafety_pipeline.filters import (  # noqa: E402
    build_centroid,
    load_vectors,
)


def parse_sweep(spec: str) -> list[float]:
    lo, hi, step = (float(x) for x in spec.split(":"))
    n = round((hi - lo) / step)
    return [round(lo + i * step, 4) for i in range(n + 1)]


def confusion(scores: dict[str, float], labels: dict[str, bool], tau: float) -> dict[str, Counts]:
    """Per-paper outcome at threshold tau (score >= tau predicts relevant)."""
    return {pid: outcome(scores[pid] >= tau, label) for pid, label in labels.items()}


def totals(per_paper: dict[str, Counts]) -> Counts:
    return sum(per_paper.values(), Counts())


def report(name: str, scores: dict[str, float], labels: dict[str, bool],
           floors: list[float]) -> tuple[float, list[dict]]:
    """Print the sweep table; return (best-F1 tau, sweep rows for the run log)."""
    print(f"\n{BLUE}{name}{RESET}")
    print(f"{'tau':>7}  {'precision':>9}  {'recall':>7}  {'f1':>6}  {'tp':>4}  {'fp':>4}  {'fn':>4}")
    best = None
    rows = []
    for tau in floors:
        c = totals(confusion(scores, labels, tau))
        p, r, f1 = prf1(c.tp, c.fp, c.fn)
        print(f"{fmt_tau(tau):>7}  {p:>9.3f}  {r:>7.3f}  {f1:>6.3f}  {c.tp:>4}  {c.fp:>4}  {c.fn:>4}")
        rows.append({"tau": tau, **metrics_dict(c)})
        if best is None or f1 > best[1]:
            best = (tau, f1)
    print(f"{GREEN}{name}:{RESET} best F1={best[1]:.3f} at tau={fmt_tau(best[0])}")
    return best[0], rows


def misclassified(per_paper: dict[str, Counts], scores: dict[str, float], tau: float) -> tuple[list[str], list[str]]:
    """(false positives, false negatives), each sorted by |score - tau|, nearest first."""
    def by_margin(pids: list[str]) -> list[str]:
        return sorted(pids, key=lambda pid: (abs(scores[pid] - tau), pid))

    fps = by_margin([pid for pid, c in per_paper.items() if c.fp])
    fns = by_margin([pid for pid, c in per_paper.items() if c.fn])
    return fps, fns


def report_at(heading: str, tau: float, scores: dict[str, float], labels: dict[str, bool],
              titles: dict[str, str], *, n_boot: int, boot_seed: int) -> dict:
    """Print metrics, CI and FP/FN listing at one tau; return them for the run log."""
    per_paper = confusion(scores, labels, tau)
    c = totals(per_paper)
    p, r, f1 = prf1(c.tp, c.fp, c.fn)
    ci = bootstrap_ci(list(per_paper.values()), n=n_boot, seed=boot_seed)
    print(f"\n{BLUE}{heading} tau={fmt_tau(tau)}{RESET}  {fmt_metric('precision', p, ci)}  "
          f"{fmt_metric('recall', r, ci)}  {fmt_metric('f1', f1, ci)}  "
          f"(tp={c.tp} fp={c.fp} fn={c.fn} tn={c.tn})")
    for note in ci_note_lines(ci):
        print(f"  {note}")

    fps, fns = misclassified(per_paper, scores, tau)
    width = max((len(pid) for pid in fps + fns), default=0)
    for kind, pids, hint in (("false positives", fps, "kept, labeled not relevant"),
                             ("false negatives", fns, "dropped, labeled relevant")):
        print(f"  {YELLOW}{kind}{RESET} ({len(pids)}, {hint}; nearest tau first)")
        if not pids:
            print("    none")
        for pid in pids:
            score = scores[pid]
            print(f"    {pid:<{width}}  {score:.4f} ({score - tau:+.4f})  {truncate(titles.get(pid), 70)}")
    return {"metrics": {"tau": tau, **metrics_dict(c)}, "ci": ci, "misclassified": {"fp": fps, "fn": fns}}


def evaluate(name: str, scores: dict[str, float], labels: dict[str, bool], titles: dict[str, str],
             floors: list[float], at: float | None, boot: dict) -> tuple[float, list[dict], dict[str, dict]]:
    """The sweep, then metrics at the best-F1 tau and at `at`: (best tau,
    sweep rows, fmt_tau(tau) -> metrics/ci/misclassified)."""
    best_tau, sweep_rows = report(name, scores, labels, floors)
    at_tau = {fmt_tau(best_tau): report_at("best-F1", best_tau, scores, labels, titles, **boot)}
    print(f"  {YELLOW}note:{RESET} best tau was picked on these same {len(labels)} papers, so its F1 is "
          f"optimistic; the CI doesn't cover that selection.")
    if at is not None and fmt_tau(at) not in at_tau:
        at_tau[fmt_tau(at)] = report_at("--at", at, scores, labels, titles, **boot)
    return best_tau, sweep_rows, at_tau


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=None, help="PostgreSQL DSN; defaults to $DATABASE_URL")
    ap.add_argument("--seeds", default="seeds.txt")
    ap.add_argument("--sweep", default="0.80:0.98:0.01", help="lo:hi:step for the tau range")
    ap.add_argument("--at", type=float, default=None, metavar="TAU",
                    help="Also list misclassified papers at this tau (best-F1 tau is always listed)")
    ap.add_argument("--bootstrap", type=non_negative_int, default=1000, metavar="N",
                    help="Bootstrap resamples for 95%% CIs (0 = off)")
    ap.add_argument("--bootstrap-seed", type=int, default=0, help="RNG seed for the bootstrap")
    add_gold_args(ap, "relevance-v1")
    ap.add_argument("--no-log", action="store_true", help=f"Don't append this run to {RUN_LOG_PATH}")
    args = ap.parse_args()

    eval_set, eval_path = load_set_or_exit(args.set)
    resolved = resolve_set(eval_set["aids"], load_annotations(), "relevant", args.gold_policy,
                           rubric_sha=args.rubric_sha)
    print(f"{BLUE}eval:{RESET} set {eval_set['name']!r}, {resolved.header()}")
    if not resolved.gold:
        print(f"{YELLOW}eval:{RESET} no papers in this set have a gold relevance label under this policy.")
        return 1

    labels = {pid: g.value for pid, g in resolved.gold.items()}
    titles = eval_set["titles"]
    ids = list(labels.keys())
    n_pos = sum(labels.values())
    print(f"{BLUE}eval:{RESET} {len(ids)} papers labeled ({n_pos} relevant, {len(ids) - n_pos} not)\n")

    conn = connect(args.db)
    try:
        V = load_vectors(conn, ids)
        missing = [pid for pid in ids if pid not in V]
        if missing:
            print(f"{YELLOW}eval:{RESET} {len(missing)} labeled paper(s) missing embeddings, skipping them.")
        ids = [pid for pid in ids if pid in V]
        if not ids:
            print(f"{YELLOW}eval:{RESET} no scorable papers.")
            return 1
        labels = {pid: labels[pid] for pid in ids}

        C = build_centroid(conn, args.seeds)
        scores = {pid: float(V[pid] @ C) for pid in ids}
    finally:
        conn.close()

    if resolved.restrict(ids).judge_note():  # the papers actually scored
        print(f"{BLUE}eval:{RESET} metrics below are {resolved.restrict(ids).judge_note()}")
    floors = parse_sweep(args.sweep)
    boot = {"n_boot": args.bootstrap, "boot_seed": args.bootstrap_seed}
    if args.at is not None:
        args.at = round(args.at, 4)  # the sweep's precision, so the logged tau is the one scored
    # Human and LLM gold never pool in what is printed: with both, each kind
    # gets its own sweep (the run log keeps the pooled numbers in `metrics`
    # for comparability, and adds `metrics_by_gold`).
    scored = resolved.restrict(ids)
    tiers = scored.tier_aids()
    if scored.mixed:
        with contextlib.redirect_stdout(io.StringIO()):
            best_tau, sweep_rows, at_tau = evaluate("centroid (raw cosine)", scores, labels, titles, floors,
                                                    args.at, boot)
    else:
        best_tau, sweep_rows, at_tau = evaluate("centroid (raw cosine)", scores, labels, titles, floors, args.at, boot)
    by_gold: dict[str, dict] = {}
    if tiers["human"]:
        for kind, label in (("human", "human gold"), ("llm", "LLM gold, agreement with the judge")):
            if not tiers[kind]:
                continue
            sub = {pid: labels[pid] for pid in tiers[kind]}
            out = io.StringIO()
            with contextlib.redirect_stdout(out if not scored.mixed else sys.stdout):
                k_best, _, k_at = evaluate(f"centroid (raw cosine), on {label} (n={len(sub)})", scores, sub, titles,
                                           floors, args.at, boot)
            by_gold[kind] = {"n": len(sub), "best_tau": k_best,
                             "metrics": {t: v["metrics"] for t, v in k_at.items()},
                             "ci": {t: v["ci"] for t, v in k_at.items()}}

    print(f"\n{YELLOW}eval:{RESET} pick based on whether you'd rather over- or under-keep "
          f"(precision vs recall), not F1 alone -- then re-check a few papers by eye before "
          f"changing the production tau. Stage 2 is meant to be loose: the LLM "
          f"classification stage makes the real relevance call, so favour recall.")

    if not args.no_log:
        lo, hi, step = (float(x) for x in args.sweep.split(":"))
        record = build_run_record(
            "eval_filter",
            eval_set_path=eval_path,
            eval_set_name=eval_set["name"],
            n_papers=len(ids),
            gold=gold_fields([resolved.restrict(ids)], args.rubric_sha),  # scored papers only
            prompt_sha=None,  # the centroid filter has no prompt
            predictions={pid: {"score": scores[pid]} for pid in ids},
            metrics={k: v["metrics"] for k, v in at_tau.items()},
            ci={k: v["ci"] for k, v in at_tau.items()},
            misclassified={k: v["misclassified"] for k, v in at_tau.items()},
            extra={
                "seeds": file_fingerprint(Path(args.seeds)),
                "sweep": {"lo": lo, "hi": hi, "step": step, "rows": sweep_rows},
                "best_tau": best_tau,
                **({"metrics_by_gold": by_gold} if by_gold else {}),
                "at_tau": args.at,
                "missing_embeddings": missing,
                "bootstrap": {"n": args.bootstrap, "seed": args.bootstrap_seed},
            },
        )
        path = append_run_log(record)
        print(f"\n{GREEN}eval:{RESET} logged run to {path} (--no-log to skip)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
