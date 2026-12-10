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
    bootstrap_ci,
    build_run_record,
    ci_note_lines,
    fmt_metric,
    load_set_or_exit,
    metrics_dict,
    non_negative_int,
    outcome,
    prf1,
    truncate,
)
from _labels import gold_fields, load_annotations, resolve_set, resolve_tag_set  # noqa: E402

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
    ap.add_argument("--no-log", action="store_true", help=f"Don't append this run to {RUN_LOG_PATH}")
    args = ap.parse_args()
    if args.stored and args.model is not None:
        ap.error("--model has no effect with --stored: stored verdicts keep the model that made them")
    args.model = args.model or config.LLM_MODEL

    eval_set, eval_path = load_set_or_exit(args.set)
    annotations = load_annotations()
    gold_kw = {"policy": args.gold_policy, "rubric_sha": args.rubric_sha}
    rel_gold = resolve_set(eval_set["aids"], annotations, "relevant", **gold_kw)
    tag_gold = resolve_tag_set(rel_gold, annotations, rubric_sha=args.rubric_sha)
    print(f"{BLUE}eval:{RESET} set {eval_set['name']!r}, {rel_gold.header()}")
    print(f"{BLUE}eval:{RESET} set {eval_set['name']!r}, {tag_gold.header()}")
    for task, rs in (("relevance", rel_gold), ("tag", tag_gold)):
        if rs.judge_note():
            print(f"{BLUE}eval:{RESET} {task} metrics below are {rs.judge_note()}")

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
        print(f"{BLUE}eval:{RESET} scoring {len(ids)} papers against model={args.model!r} prompt_sha={PROMPT_SHA}\n")

    results: dict[str, PaperResult] = {}
    predictions: dict[str, dict] = {}
    total_usage = TokenUsage()
    error_ids: list[str] = []

    for pid in ids:
        title, summary = text_by_id[pid]
        gold_relevant = rel_gold.gold[pid].value
        gold_tags: dict[str, bool] = tag_gold.gold[pid].value if pid in tag_gold.gold else {}

        if args.stored:
            pred = stored_by_id[pid]
            results[pid] = score_paper(gold_relevant, gold_tags, pred["relevant"], set(pred["tags"]))
            predictions[pid] = pred
            continue

        try:
            classification, usage = classify_paper(title, summary or "", model=args.model)
        except Exception as exc:
            error_ids.append(pid)
            print(f"{YELLOW}eval:{RESET} error classifying {pid}: {exc}")
            continue

        total_usage.prompt_tokens += usage.prompt_tokens
        total_usage.cached_tokens += usage.cached_tokens
        total_usage.completion_tokens += usage.completion_tokens

        results[pid] = score_paper(gold_relevant, gold_tags, classification.relevant, set(classification.tags))
        predictions[pid] = {"relevant": classification.relevant, "tags": classification.tags,
                            "confidence": classification.confidence, "reason": classification.reason}

    rel = sum((r.relevance for r in results.values()), Counts())
    tag = sum((r.tags for r in results.values()), Counts())
    rel_p, rel_r, rel_f1 = prf1(rel.tp, rel.fp, rel.fn)
    tag_p, tag_r, tag_f1 = prf1(tag.tp, tag.fp, tag.fn)

    boot = {"n": args.bootstrap, "seed": args.bootstrap_seed}
    rel_ci = bootstrap_ci([r.relevance for r in results.values()], **boot)
    # Resample whole papers: each paper's tag decisions move together.
    # Papers with no reviewed tags (labeled not relevant) add zero counts.
    tag_ci = bootstrap_ci([r.tags for r in results.values()], **boot)

    print(f"{BLUE}relevance{RESET}  {fmt_metric('precision', rel_p, rel_ci)}  {fmt_metric('recall', rel_r, rel_ci)}  "
          f"{fmt_metric('f1', rel_f1, rel_ci)}  (tp={rel.tp} fp={rel.fp} fn={rel.fn} tn={rel.tn})")
    for note in ci_note_lines(rel_ci):
        print(f"           {note}")
    print(f"{BLUE}tags{RESET}       {fmt_metric('precision', tag_p, tag_ci)}  {fmt_metric('recall', tag_r, tag_ci)}  "
          f"{fmt_metric('f1', tag_f1, tag_ci)}  (tp={tag.tp} fp={tag.fp} fn={tag.fn})")
    for note in ci_note_lines(tag_ci):
        print(f"           {note}")
    if error_ids:
        print(f"{YELLOW}eval:{RESET} {len(error_ids)} paper(s) failed to classify (parse/retry errors).")

    print_listings(results, {pid: text_by_id[pid][0] for pid in results})

    cost = 0.0 if args.stored else estimate_cost(args.model, total_usage)
    cost_str = "n/a" if cost is None else (f"${cost:.2f}" if cost >= 0.01 else f"${cost:.4f}")
    print(
        f"\n{GREEN}eval:{RESET} tokens(prompt={total_usage.prompt_tokens} "
        f"cached={total_usage.cached_tokens} completion={total_usage.completion_tokens}) "
        f"est_cost={cost_str}"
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
            metrics={"relevance": metrics_dict(rel), "tags": metrics_dict(tag)},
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
                "mode": "stored" if args.stored else "live",
                "model": (common_value(p["model"] for p in predictions.values()) if args.stored else args.model),
                "limit": args.limit,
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
