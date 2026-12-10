#!/usr/bin/env python3
"""
Score the LLM classification stage (llm_classify.py) against the labels of
an eval set in evals/ (default: llm-v1; see evals/README.md), WITHOUT
writing to the production `papers` table -- reads paper text read-only,
calls llm_classify.classify_paper directly for each labeled paper, and
reports relevance precision/recall/F1 plus tag-level micro
precision/recall/F1 (only over taxonomy phrases the labeller actually
reviewed for a paper). Also prints running token/cost totals, since this
script itself spends LLM API budget.

Usage:
    python scripts/eval_llm_classify.py
    python scripts/eval_llm_classify.py --limit 10   # cheap smoke-test
    python scripts/eval_llm_classify.py --bootstrap 0   # skip confidence intervals
    python scripts/eval_llm_classify.py --no-log        # don't append to data/eval_runs.jsonl
    python scripts/eval_llm_classify.py --set llm-v1 --gold-policy human-only
    python scripts/eval_llm_classify.py --set random-relevant-v1 --stored   # production's verdicts, no API call
    python scripts/eval_llm_classify.py --set borderline-v1 --repeats 3      # 3 samples per paper, flip rate

Live predictions go through the cache in data/llm_cache/ (_llm_cache.py),
keyed by (model, prompt_sha, aid, repeat): a paper scored before costs
nothing, and only cache misses call the API. --repeats N scores repeat 0
(so metrics mean the same as a single run) and reports the flip rate: the
share of papers whose N verdicts disagree. With N >= 2 it also compares
run agreement with the model's own confidence as a signal of errors.

--stored scores the verdicts production stored in `papers` (llm_relevant,
llm_tags) instead of classifying live: free, and the way to measure
production itself (e.g. its precision on random-relevant-v1). Stored
verdicts may come from several prompt versions; each prediction in the run
log carries its own prompt_sha (llm_prompt_sha, null before it was stored),
and the record's top-level prompt_sha is set only if they all agree.

Gold labels are resolved from evals/labels/annotations.jsonl under
--gold-policy; the header says how many came from humans, LLM judges or
the legacy migration, and how many were contested (left out). Against LLM
labels the metrics measure agreement with that judge, not accuracy. The
run log records the classifier's PROMPT_SHA and every prediction.

After the totals it lists the relevance false positives / negatives and,
per paper, the reviewed taxonomy phrases the model missed or wrongly added.
95% CIs are a percentile bootstrap over papers (for tags too: a paper's
tag decisions are resampled together, not independently).
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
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
    auroc,
    bootstrap_ci,
    build_run_record,
    ci_note_lines,
    flip_stats,
    fmt_metric,
    load_set_or_exit,
    metrics_dict,
    non_negative_int,
    outcome,
    prf1,
    truncate,
)
from _labels import gold_fields, load_annotations, resolve_set, resolve_tag_set  # noqa: E402
from _llm_cache import EST_USD_PER_CALL, LlmCache, classify_with_cache, count_misses  # noqa: E402

from aisafety_pipeline import config  # noqa: E402
from aisafety_pipeline.db import connect  # noqa: E402
from aisafety_pipeline.llm_classify import PROMPT_SHA, TokenUsage, classify_paper, estimate_cost  # noqa: E402

STORED_COLUMNS = "llm_relevant, llm_tags, llm_confidence, llm_reason, llm_prompt_sha, llm_model"


def stored_prediction(row) -> dict | None:
    """The run-log prediction for a paper's stored production verdict, or
    None if production never classified it."""
    if row["llm_relevant"] is None:
        return None
    return {"relevant": bool(row["llm_relevant"]), "tags": list(row["llm_tags"] or []),
            "confidence": row["llm_confidence"], "reason": row["llm_reason"],
            "prompt_sha": row["llm_prompt_sha"], "model": row["llm_model"]}


def common_value(values) -> str | None:
    """The single value shared by all of `values`, else None."""
    distinct = set(values)
    return distinct.pop() if len(distinct) == 1 else None


def positive_int(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be >= 1, got {n}")
    return n


CONFIDENCE_BUCKETS = ((None, 0.8, "<0.8"), (0.8, 0.9, "0.8-0.9"), (0.9, None, ">=0.9"))


def error_signals(rows: list[tuple[bool, bool, float | None]]) -> dict:
    """Which signal flags the classifier's errors: run disagreement or its
    own confidence? `rows` holds (correct, split, confidence) per paper,
    where `correct` is repeat 0 against gold and `split` says the repeats
    disagreed. Returns the error rate among split vs unanimous papers, per
    confidence bucket, and the AUROC of confidence for telling correct
    from wrong (0.5 = no information)."""
    def rate(sub):
        return {"n": len(sub), "errors": sum(not c for c in sub), "rate": (sum(not c for c in sub) / len(sub)) if sub else None}

    out = {"split": rate([c for c, s, _ in rows if s]), "unanimous": rate([c for c, s, _ in rows if not s]),
           "confidence": {}}
    for lo, hi, name in CONFIDENCE_BUCKETS:
        out["confidence"][name] = rate([c for c, _, conf in rows if conf is not None
                                        and (lo is None or conf >= lo) and (hi is None or conf < hi)])
    scored = [(conf, c) for c, _, conf in rows if conf is not None]
    out["confidence_auroc"] = auroc([x for x, _ in scored], [y for _, y in scored]) if scored else None
    return out


def print_error_signals(sig: dict) -> None:
    def fmt(r):
        return "n/a" if r["rate"] is None else f"{r['errors']}/{r['n']} = {r['rate']:.1%}"

    print(f"\n{BLUE}error signals{RESET} (repeat 0 vs gold)")
    print(f"  runs split:      {fmt(sig['split'])}")
    print(f"  runs unanimous:  {fmt(sig['unanimous'])}")
    for name, r in sig["confidence"].items():
        print(f"  confidence {name:<8} {fmt(r)}")
    a = sig["confidence_auroc"]
    print(f"  confidence AUROC (correct vs wrong): {'n/a' if a is None else f'{a:.3f}'}")


@dataclass
class PaperResult:
    relevance: Counts
    tags: Counts
    missed: list[str] = field(default_factory=list)  # reviewed-correct phrases the model didn't predict
    extra: list[str] = field(default_factory=list)   # predicted phrases the gold label marks wrong


def score_paper(gold_relevant: bool, gold_tags: dict[str, bool],
                pred_relevant: bool, pred_tags: set[str]) -> PaperResult:
    """Score one paper. Tags are scored only over phrases the labeller reviewed;
    an unreviewed predicted phrase counts for nothing either way."""
    missed = [ph for ph, ok in gold_tags.items() if ok and ph not in pred_tags]
    extra = [ph for ph, ok in gold_tags.items() if not ok and ph in pred_tags]
    tp = sum(1 for ph, ok in gold_tags.items() if ok and ph in pred_tags)
    return PaperResult(
        relevance=outcome(pred_relevant, gold_relevant),
        tags=Counts(tp=tp, fp=len(extra), fn=len(missed)),
        missed=missed,
        extra=extra,
    )


def summarize(results: dict[str, PaperResult], boot: dict) -> dict:
    """Summed relevance and tag counts over `results`, with bootstrap CIs
    over whole papers (each paper's tag decisions move together; papers
    with no reviewed tags add zero counts)."""
    return {
        "rel": sum((r.relevance for r in results.values()), Counts()),
        "tag": sum((r.tags for r in results.values()), Counts()),
        "ci": {"relevance": bootstrap_ci([r.relevance for r in results.values()], **boot),
               "tags": bootstrap_ci([r.tags for r in results.values()], **boot)},
    }


def metrics_by_gold(by_gold: dict[str, dict], tiers: dict[str, list[str]]) -> dict:
    """Run-log `metrics_by_gold`: per kind of gold, its paper count, metrics
    and CIs."""
    return {kind: {"n": len(tiers[kind]), "relevance": metrics_dict(m["rel"]), "tags": metrics_dict(m["tag"]),
                   "ci": m["ci"]} for kind, m in by_gold.items()}


def print_metrics(m: dict) -> None:
    for name, c, ci, tn in (("relevance", m["rel"], m["ci"]["relevance"], True),
                            ("tags", m["tag"], m["ci"]["tags"], False)):
        p, r, f1 = prf1(c.tp, c.fp, c.fn)
        counts = f"tp={c.tp} fp={c.fp} fn={c.fn}" + (f" tn={c.tn}" if tn else "")
        print(f"{BLUE}{name}{RESET}{' ' * (11 - len(name))}{fmt_metric('precision', p, ci)}  {fmt_metric('recall', r, ci)}  "
              f"{fmt_metric('f1', f1, ci)}  ({counts})")
        for note in ci_note_lines(ci):
            print(f"           {note}")


def print_listings(results: dict[str, PaperResult], titles: dict[str, str]) -> None:
    width = max((len(pid) for pid in results), default=0)

    def line(pid: str) -> str:
        return f"    {pid:<{width}}  {truncate(titles.get(pid), 70)}"

    for kind, attr, hint in (("relevance false positives", "fp", "model said relevant, label says not"),
                             ("relevance false negatives", "fn", "model said not relevant, label says relevant")):
        pids = [pid for pid, r in results.items() if getattr(r.relevance, attr)]
        print(f"\n  {YELLOW}{kind}{RESET} ({len(pids)}, {hint})")
        if not pids:
            print("    none")
        for pid in pids:
            print(line(pid))

    tag_errors = [pid for pid, r in results.items() if r.missed or r.extra]
    print(f"\n  {YELLOW}tag errors{RESET} ({len(tag_errors)} paper(s); reviewed phrases only)")
    if not tag_errors:
        print("    none")
    for pid in tag_errors:
        r = results[pid]
        print(line(pid))
        if r.missed:
            print(f"      {BLUE}missed:{RESET} {', '.join(r.missed)}")
        if r.extra:
            print(f"      {BLUE}extra:{RESET}  {', '.join(r.extra)}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=None, help="PostgreSQL DSN; defaults to $DATABASE_URL")
    ap.add_argument("--model", default=None, help=f"Classifier model for live runs (default: {config.LLM_MODEL})")
    ap.add_argument("--limit", type=int, default=None, help="Score at most N eval-set papers")
    ap.add_argument("--bootstrap", type=non_negative_int, default=1000, metavar="N",
                    help="Bootstrap resamples for 95%% CIs (0 = off)")
    ap.add_argument("--bootstrap-seed", type=int, default=0, help="RNG seed for the bootstrap")
    add_gold_args(ap, "llm-v1")
    ap.add_argument("--stored", action="store_true",
                    help="Score the verdicts stored in `papers` (production) instead of classifying live; no API call")
    ap.add_argument("--repeats", type=positive_int, default=1, metavar="N",
                    help="Samples per paper (cached; only misses call the API). Metrics use repeat 0; "
                         "N >= 2 adds the flip rate")
    ap.add_argument("--no-log", action="store_true", help=f"Don't append this run to {RUN_LOG_PATH}")
    args = ap.parse_args()
    if args.stored and args.model is not None:
        ap.error("--model has no effect with --stored: stored verdicts keep the model that made them")
    if args.stored and args.repeats > 1:
        ap.error("--repeats needs live runs: production stored one verdict per paper")
    args.model = args.model or config.LLM_MODEL

    eval_set, eval_path = load_set_or_exit(args.set)
    annotations = load_annotations()
    gold_kw = {"policy": args.gold_policy, "rubric_sha": args.rubric_sha}
    rel_gold = resolve_set(eval_set["aids"], annotations, "relevant", **gold_kw)
    tag_gold = resolve_tag_set(rel_gold, annotations, rubric_sha=args.rubric_sha)
    print(f"{BLUE}eval:{RESET} set {eval_set['name']!r}, {rel_gold.header()}")
    print(f"{BLUE}eval:{RESET} set {eval_set['name']!r}, {tag_gold.header()}")

    # A paper is scored only if its relevance has a gold label. Its tags are
    # scored over the phrases its tag gold reviewed: none if its relevance
    # gold is false, or if the labeller tier behind its relevance gold
    # gave no tags (resolve_tag_set).
    ids = [aid for aid in eval_set["aids"] if aid in rel_gold.gold]
    if args.limit is not None:
        ids = ids[: args.limit]

    conn = connect(args.db)
    try:
        rows = conn.execute(
            f"SELECT id, title, summary{', ' + STORED_COLUMNS if args.stored else ''} FROM papers WHERE id = ANY(%s)",
            (ids,),
        ).fetchall()
    finally:
        conn.close()
    text_by_id = {r["id"]: (r["title"], r["summary"]) for r in rows}
    stored_by_id = {r["id"]: stored_prediction(r) for r in rows} if args.stored else {}
    missing = [pid for pid in ids if pid not in text_by_id]
    if missing:
        print(f"{YELLOW}eval:{RESET} {len(missing)} eval-set paper(s) no longer in `papers`, skipping them.")
    ids = [pid for pid in ids if pid in text_by_id]
    unclassified: list[str] = []
    if args.stored:
        unclassified = [pid for pid in ids if stored_by_id[pid] is None]
        if unclassified:
            print(f"{YELLOW}eval:{RESET} {len(unclassified)} paper(s) have no stored verdict, skipping them.")
        ids = [pid for pid in ids if stored_by_id[pid] is not None]
    if not ids:
        print(f"{YELLOW}eval:{RESET} no scorable papers.")
        return 1

    if args.stored:
        shas = {stored_by_id[pid]["prompt_sha"] for pid in ids}
        print(f"{BLUE}eval:{RESET} scoring {len(ids)} papers' STORED production verdicts "
              f"(prompt_sha: {', '.join(sorted(str(s) for s in shas))}); no API call\n")
    else:
        print(f"{BLUE}eval:{RESET} scoring {len(ids)} papers against model={args.model!r} prompt_sha={PROMPT_SHA}"
              f"{f', {args.repeats} repeats each' if args.repeats > 1 else ''}")

    total_usage = TokenUsage()
    error_ids: list[str] = []
    cache_stats = None
    repeat_preds: dict[str, list[dict]] = {}
    if args.stored:
        predictions = {pid: stored_by_id[pid] for pid in ids}
    else:
        cache = LlmCache()
        misses = count_misses(cache, ids, model=args.model, sha=PROMPT_SHA, repeats=args.repeats)
        print(f"{BLUE}eval:{RESET} cache: {len(ids) * args.repeats - misses} hits, {misses} API calls "
              f"(est ~${misses * EST_USD_PER_CALL:.2f})\n")

        def classify(title: str, abstract: str) -> tuple[dict, dict]:
            c, u = classify_paper(title, abstract or "", model=args.model)
            return ({"relevant": c.relevant, "tags": c.tags, "confidence": c.confidence, "reason": c.reason},
                    {"prompt": u.prompt_tokens, "cached": u.cached_tokens, "completion": u.completion_tokens})

        run = classify_with_cache(
            cache, ids, text_by_id, model=args.model, sha=PROMPT_SHA, repeats=args.repeats, classify=classify,
            on_error=lambda pid, exc: print(f"{YELLOW}eval:{RESET} error classifying {pid}: {exc}"))
        # A paper is scored if its repeat 0 succeeded, whatever its later
        # repeats did, so metrics match a single run; it is an error only
        # without a repeat 0. Flip stats need every repeat.
        error_ids = [pid for pid, preds in run.predictions.items() if preds[0] is None]
        total_usage = TokenUsage(run.usage["prompt"], run.usage["cached"], run.usage["completion"])
        cache_stats = {"hits": run.hits, "api_calls": run.api_calls}
        repeat_preds = {pid: preds for pid, preds in run.predictions.items() if None not in preds}
        predictions = {pid: preds[0] for pid, preds in run.predictions.items() if preds[0] is not None}
        partial = [pid for pid, preds in run.predictions.items() if preds[0] is not None and None in preds]
        if partial:
            print(f"{YELLOW}eval:{RESET} {len(partial)} paper(s) scored on repeat 0 but left out of the flip rate "
                  "(a later repeat failed).")

    results: dict[str, PaperResult] = {}
    for pid, pred in predictions.items():
        gold_tags: dict[str, bool] = tag_gold.gold[pid].value if pid in tag_gold.gold else {}
        results[pid] = score_paper(rel_gold.gold[pid].value, gold_tags, pred["relevant"], set(pred["tags"]))

    # Notes on the papers actually scored (after --limit and skips), so the
    # human-gold count they mention matches the blocks below.
    for task, rs in (("relevance", rel_gold.restrict(results)), ("tag", tag_gold.restrict(results))):
        if rs.judge_note():
            print(f"{BLUE}eval:{RESET} {task} metrics below are {rs.judge_note()}")
    boot = {"n": args.bootstrap, "seed": args.bootstrap_seed}
    pooled = summarize(results, boot)
    rel, tag, rel_ci, tag_ci = pooled["rel"], pooled["tag"], pooled["ci"]["relevance"], pooled["ci"]["tags"]
    # Human and LLM gold never pool in what is printed: with both, each kind
    # gets its own block (the run log keeps the pooled numbers in `metrics`
    # for comparability, and adds `metrics_by_gold`).
    by_gold: dict[str, dict] = {}
    tiers = rel_gold.restrict(results).tier_aids()
    if tiers["human"]:
        by_gold = {kind: summarize({pid: results[pid] for pid in aids}, boot) for kind, aids in tiers.items() if aids}
    if rel_gold.restrict(results).mixed:
        for kind, label in (("human", "on human gold"), ("llm", "on LLM gold (agreement with the judge)")):
            print(f"{BLUE}{label}{RESET} (n={len(tiers[kind])})")
            print_metrics(by_gold[kind])
    else:
        print_metrics(pooled)
    if error_ids:
        print(f"{YELLOW}eval:{RESET} {len(error_ids)} paper(s) failed to classify (parse/retry errors).")

    flip = None
    signals = None
    if args.repeats > 1 and repeat_preds:
        flip = flip_stats({pid: [p["relevant"] for p in preds] for pid, preds in repeat_preds.items()})
        p01 = flip["pair01"]
        print(f"{BLUE}flip{RESET}       {flip['split']}/{flip['n']} papers split across {flip['repeats']} repeats "
              f"(flip rate {flip['flip_rate']:.1%}); repeat 0 vs 1: {p01['flips']} = {p01['rate']:.1%}")
        signals = error_signals([(not (results[pid].relevance.fp or results[pid].relevance.fn),
                                  pid in flip["split_aids"], predictions[pid].get("confidence"))
                                 for pid in results])
        print_error_signals(signals)

    print_listings(results, {pid: text_by_id[pid][0] for pid in results})

    cost = 0.0 if args.stored or not total_usage.prompt_tokens else estimate_cost(args.model, total_usage)
    cost_str = "n/a" if cost is None else (f"${cost:.2f}" if cost >= 0.01 else f"${cost:.4f}")
    print(
        f"\n{GREEN}eval:{RESET} tokens(prompt={total_usage.prompt_tokens} "
        f"cached={total_usage.cached_tokens} completion={total_usage.completion_tokens}) "
        f"est_cost={cost_str}"
        + (f" ({cache_stats['api_calls']} API calls, {cache_stats['hits']} cache hits)" if cache_stats else "")
    )

    if not args.no_log:
        record = build_run_record(
            "eval_llm_classify",
            eval_set_path=eval_path,
            eval_set_name=eval_set["name"],
            n_papers=len(results),
            # Over the scored papers only, so a --limit run doesn't log the
            # full set's label counts and gold_sha.
            gold=gold_fields([rel_gold.restrict(results), tag_gold.restrict(results)], args.rubric_sha),
            prompt_sha=(common_value(p["prompt_sha"] for p in predictions.values()) if args.stored else PROMPT_SHA),
            predictions=predictions,
            metrics={"relevance": metrics_dict(rel), "tags": metrics_dict(tag),
                     **({"flip": flip, "error_signals": signals} if flip else {})},
            ci={"relevance": rel_ci, "tags": tag_ci},
            misclassified={
                "relevance": {
                    "fp": [pid for pid, r in results.items() if r.relevance.fp],
                    "fn": [pid for pid, r in results.items() if r.relevance.fn],
                },
                "tags": {pid: {"missed": r.missed, "extra": r.extra}
                         for pid, r in results.items() if r.missed or r.extra},
            },
            extra={
                **({"metrics_by_gold": metrics_by_gold(by_gold, tiers)} if by_gold else {}),
                "mode": "stored" if args.stored else "live",
                "model": (common_value(p["model"] for p in predictions.values()) if args.stored else args.model),
                "limit": args.limit,
                "repeats": args.repeats,
                "cache": cache_stats,
                **({"repeat_predictions": repeat_preds} if args.repeats > 1 else {}),
                "no_stored_verdict": unclassified,
                "errors": {"count": len(error_ids), "aids": error_ids},
                "missing_from_papers": missing,
                "usage": {"prompt": total_usage.prompt_tokens, "cached": total_usage.cached_tokens,
                          "completion": total_usage.completion_tokens},
                "est_cost_usd": cost,
                "bootstrap": {"n": args.bootstrap, "seed": args.bootstrap_seed},
            },
        )
        path = append_run_log(record)
        print(f"{GREEN}eval:{RESET} logged run to {path} (--no-log to skip)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
