#!/usr/bin/env python3
"""
Validate the Claude judge (scripts/judge_labels.py) without human labels,
from what is already in the label store. No API calls and no DB access.

Sections:
1. Self-agreement: how often the judge's two samples of one paper disagree
   on relevance (flip rate), Cohen's kappa between sample 1 and sample 2,
   and how often their tags differ when both say relevant.
2. Agreement with the legacy labels (the 80 pre-provenance labels):
   relevance agreement, then every disagreement listed with the paper
   title and the judge's rationales, for you to read; then tag agreement
   on papers both call relevant.
3. Canary (evals/sets/canary.json): the judge's verdict against each
   paper's stratum. It must be 100%.
4. How often the judge flags papers as borderline.
5. Judge vs human, per task: Cohen's kappa, a confusion table and every
   disagreement with both sides' rationales. It turns on once a task has
   --min-human (default 30) papers with human gold; until then it only
   counts them.

--vs-confidence adds a $0 check from data/eval_runs.jsonl: on each set's
latest stored and latest live classifier run, does the judge's
borderline flag line up with the classifier's own low confidence
(< --conf-threshold, default 0.9)? It prints the 2x2 table, kappa, the
AUROC of (1 - confidence) for predicting the judge's flag, and the
classifier's error rate in each cell.

Exits 2 if any judged canary paper misses its stratum, so a canary
failure can gate a script; 1 if this judge version has no annotations.

By default the report covers judgments by the current judge version
(JUDGE_MODEL, current judge prompt_sha and rubric_sha). Pass --prompt-sha
or --rubric-sha to look at an older version, and --set to restrict to
some eval sets' papers.

Usage:
    python scripts/judge_report.py
    python scripts/judge_report.py --set llm-v1 --rubric-sha be961369b4bb
"""
from __future__ import annotations

import argparse
import json
import sys
import textwrap
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from _eval_common import BLUE, GREEN, RESET, RUN_LOG_PATH, YELLOW, auroc, cohen_kappa  # noqa: E402
from _labels import (  # noqa: E402
    REPO_ROOT,
    SETS_DIR,
    index_annotations,
    is_legacy,
    latest_human_annotations,
    latest_judge_annotations,
    load_annotations,
    load_set,
    resolve_gold,
    rubric_sha,
)
from judge_labels import JUDGE_MODEL, judge_prompt_sha  # noqa: E402

# Sets the --vs-confidence check reads runs of (Session C/D).
CONFIDENCE_SETS = ("random-relevant-v1", "random-rejected-v1", "borderline-v1")
CANARY_EXPECTED = {"clear-safety": True, "clear-unrelated": False}


def is_judge(a: dict, labeller_id: str, prompt_sha: str | None, rubric_sha_: str | None) -> bool:
    lab = a["labeller"]
    return (lab["kind"] == "llm" and not is_legacy(a) and lab["id"] == labeller_id
            and (prompt_sha is None or lab.get("prompt_sha") == prompt_sha)
            and (rubric_sha_ is None or lab.get("rubric_sha") == rubric_sha_))


def sample_pairs(judge_anns: list[dict], task: str) -> dict[str, tuple[dict, dict]]:
    """aid -> (sample 1, sample 2) for each paper with at least two
    annotations of `task` in one run, in file order. With several runs,
    the latest run with two samples wins."""
    by_run: dict[tuple[str, str], list[dict]] = {}
    for a in judge_anns:
        if a["task"] == task:
            by_run.setdefault((a["aid"], a["labeller"]["run_id"]), []).append(a)
    out: dict[str, tuple[dict, dict]] = {}
    for (aid, _run), anns in by_run.items():
        if len(anns) >= 2:
            out[aid] = (anns[0], anns[1])
    return out


@dataclass
class SelfAgreement:
    n_papers: int
    flips: list[str]
    kappa: float | None
    n_tag_papers: int = 0
    tag_phrase_flips: int = 0
    tag_phrases: int = 0
    tag_papers_differing: list[str] = field(default_factory=list)

    @property
    def flip_rate(self) -> float | None:
        return len(self.flips) / self.n_papers if self.n_papers else None


def self_agreement(judge_anns: list[dict]) -> SelfAgreement:
    rel = sample_pairs(judge_anns, "relevant")
    pairs = {aid: (a["value"], b["value"]) for aid, (a, b) in rel.items()}
    out = SelfAgreement(len(pairs), sorted(aid for aid, (a, b) in pairs.items() if a != b),
                        cohen_kappa(list(pairs.values())))
    for aid, (ta, tb) in sample_pairs(judge_anns, "tags").items():
        if pairs.get(aid) != (True, True):
            continue
        out.n_tag_papers += 1
        phrases = set(ta["value"]) | set(tb["value"])
        diff = [p for p in phrases if ta["value"].get(p) != tb["value"].get(p)]
        out.tag_phrases += len(phrases)
        out.tag_phrase_flips += len(diff)
        if diff:
            out.tag_papers_differing.append(aid)
    return out


@dataclass
class LegacyComparison:
    n_compared: int = 0
    n_agree: int = 0
    judge_contested: list[str] = field(default_factory=list)
    disagreements: list[tuple[str, bool, bool]] = field(default_factory=list)  # aid, legacy, judge
    tag_phrases: int = 0
    tag_agree: int = 0
    tag_diffs: dict[str, list[str]] = field(default_factory=dict)  # aid -> differing phrases


def compare_with_legacy(index: dict, aids: list[str]) -> LegacyComparison:
    """Judge gold (tier llm) against legacy gold (tier legacy), per paper.
    `index` must hold only the judge's annotations plus the legacy ones."""
    out = LegacyComparison()
    for aid in aids:
        legacy = resolve_gold(index, aid, "relevant", "llm-only", tier="legacy")
        judge = resolve_gold(index, aid, "relevant", "llm-only", tier="llm")
        if legacy is None or legacy.contested or judge is None:
            continue
        if judge.contested:
            out.judge_contested.append(aid)
            continue
        out.n_compared += 1
        if judge.value == legacy.value:
            out.n_agree += 1
        else:
            out.disagreements.append((aid, legacy.value, judge.value))
            continue
        if judge.value is not True:
            continue
        lt = resolve_gold(index, aid, "tags", "llm-only", tier="legacy")
        jt = resolve_gold(index, aid, "tags", "llm-only", tier="llm")
        if lt is None or jt is None or lt.contested or jt.contested:
            continue
        shared = set(lt.value) & set(jt.value)
        diff = sorted(p for p in shared if lt.value[p] != jt.value[p])
        out.tag_phrases += len(shared)
        out.tag_agree += len(shared) - len(diff)
        if diff:
            out.tag_diffs[aid] = diff
    return out


@dataclass
class CanaryResult:
    n: int = 0
    passed: int = 0
    misses: list[tuple[str, str, str]] = field(default_factory=list)  # aid, stratum, what the judge said
    unjudged: list[str] = field(default_factory=list)


def check_canary(index: dict, canary: dict) -> CanaryResult:
    out = CanaryResult()
    for aid in canary["aids"]:
        expected = CANARY_EXPECTED[canary["strata"][aid]]
        g = resolve_gold(index, aid, "relevant", "llm-only", tier="llm")
        if g is None:
            out.unjudged.append(aid)
            continue
        out.n += 1
        if not g.contested and g.value == expected:
            out.passed += 1
        else:
            said = "contested (samples disagree)" if g.contested else ("relevant" if g.value else "not relevant")
            out.misses.append((aid, canary["strata"][aid], said))
    return out


@dataclass
class HumanComparison:
    """Human gold (tier human) against this judge's gold (tier llm) on the
    papers both labelled, for one task."""

    task: str
    n_human: int = 0  # papers with scorable human gold
    human_contested: list[str] = field(default_factory=list)  # humans tied
    judge_contested: list[str] = field(default_factory=list)  # judge samples split
    no_judge: list[str] = field(default_factory=list)  # human gold, no judge label
    judge_not_relevant: list[str] = field(default_factory=list)  # tags: the judge gave none to compare
    pairs: dict[str, tuple[bool, bool]] = field(default_factory=dict)  # relevance: aid -> (human, judge)
    phrase_pairs: list[tuple[bool, bool]] = field(default_factory=list)  # tags: per (paper, phrase)
    tag_diffs: dict[str, list[str]] = field(default_factory=dict)  # tags: aid -> differing phrases

    @property
    def kappa(self) -> float | None:
        return cohen_kappa(list(self.pairs.values()) if self.task == "relevant" else self.phrase_pairs)

    def confusion(self) -> dict[tuple[bool, bool], int]:
        """(human, judge) -> count."""
        pairs = self.pairs.values() if self.task == "relevant" else self.phrase_pairs
        out = {(h, j): 0 for h in (True, False) for j in (True, False)}
        for p in pairs:
            out[p] += 1
        return out

    @property
    def disagreements(self) -> list[str]:
        return [aid for aid, (h, j) in self.pairs.items() if h != j]


def compare_with_humans(index: dict, aids: list[str], task: str) -> HumanComparison:
    """`index` must hold the human annotations plus this judge version's.
    For tags, a paper counts only when the humans' relevance gold is
    "relevant" (as in resolve_tag_set), and is compared only when the judge
    calls it relevant too, on the phrases both reviewed."""
    out = HumanComparison(task)
    for aid in aids:
        if task == "tags":
            human_rel = resolve_gold(index, aid, "relevant", "prefer-human", tier="human")
            if human_rel is None or human_rel.contested or human_rel.value is not True:
                continue  # the humans' paper has no tags to score
        human = resolve_gold(index, aid, task, "prefer-human", tier="human")
        if human is None:
            continue
        if human.contested:
            out.human_contested.append(aid)
            continue
        out.n_human += 1
        judge = resolve_gold(index, aid, task, "llm-only", tier="llm")
        if task == "tags":
            judge_rel = resolve_gold(index, aid, "relevant", "llm-only", tier="llm")
            if judge_rel is not None and judge_rel.contested:
                out.judge_contested.append(aid)
                continue
            if judge_rel is not None and judge_rel.value is False:
                out.judge_not_relevant.append(aid)  # the judge gave no tags to compare with
                continue
        if judge is None:
            out.no_judge.append(aid)
            continue
        if judge.contested:
            out.judge_contested.append(aid)
            continue
        if task == "relevant":
            out.pairs[aid] = (human.value, judge.value)
            continue
        shared = sorted(set(human.value) & set(judge.value))
        out.phrase_pairs += [(human.value[p], judge.value[p]) for p in shared]
        diff = [p for p in shared if human.value[p] != judge.value[p]]
        if diff:
            out.tag_diffs[aid] = diff
    return out


@dataclass
class ConfidenceCheck:
    """Judge borderline flag vs classifier confidence on one run's papers."""

    set_name: str
    mode: str
    ts: str
    threshold: float
    # aid -> (judge flagged borderline, classifier confidence, classifier wrong vs gold or None)
    rows: dict[str, tuple[bool, float, bool | None]] = field(default_factory=dict)

    def cells(self) -> dict[tuple[bool, bool], list[str]]:
        """(judge borderline, low confidence) -> aids."""
        out: dict[tuple[bool, bool], list[str]] = {(b, lo): [] for b in (True, False) for lo in (True, False)}
        for aid, (b, conf, _) in self.rows.items():
            out[(b, conf < self.threshold)].append(aid)
        return out

    @property
    def kappa(self) -> float | None:
        return cohen_kappa([(b, conf < self.threshold) for b, conf, _ in self.rows.values()])

    @property
    def auroc(self) -> float | None:
        return auroc([1 - conf for _, conf, _ in self.rows.values()], [b for b, _, _ in self.rows.values()])

    def error_rate(self, aids: list[str]) -> tuple[int, int]:
        """(wrong, scored) among `aids` with a gold label."""
        scored = [self.rows[a][2] for a in aids if self.rows[a][2] is not None]
        return sum(scored), len(scored)


def judge_flagged(index: dict, aid: str) -> bool | None:
    """Whether the newest judge version flagged the paper borderline in any
    sample; None if no recorded judge labelled it."""
    anns = latest_judge_annotations(index.get((aid, "relevant"), []))
    return any(a["borderline"] for a in anns) if anns else None


def confidence_check(record: dict, index: dict, threshold: float) -> ConfidenceCheck:
    out = ConfidenceCheck(record["eval_set"]["name"], record.get("mode", "?"), record["ts"], threshold)
    for aid, pred in (record.get("predictions") or {}).items():
        conf, flagged = pred.get("confidence"), judge_flagged(index, aid)
        if conf is None or flagged is None:
            continue
        # Judge gold only: human gold is never pooled with it in one rate.
        gold = resolve_gold(index, aid, "relevant", "llm-only", tier="llm")
        wrong = None if gold is None or gold.contested else pred["relevant"] != gold.value
        out.rows[aid] = (flagged, float(conf), wrong)
    return out


def latest_runs(records: list[dict], set_names: tuple[str, ...]) -> list[dict]:
    """The latest schema-2 eval_llm_classify run per (set, mode) of `set_names`."""
    latest: dict[tuple[str, str], dict] = {}
    for r in records:
        name = (r.get("eval_set") or {}).get("name")
        if r.get("script") == "eval_llm_classify" and r.get("schema", 0) >= 2 and name in set_names \
                and r.get("mode") in ("stored", "live") and r.get("limit") is None:
            latest[(name, r["mode"])] = r
    return [latest[k] for k in sorted(latest, key=lambda k: (set_names.index(k[0]), k[1] != "stored"))]


# --- printing --------------------------------------------------------------------


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{100 * x:.1f}%"


def _short(aid: str) -> str:
    return aid.rsplit("/abs/", 1)[-1]


def _print_rationales(judge_index: dict, aid: str) -> None:
    for a in judge_index.get((aid, "relevant"), []):
        verdict = "relevant" if a["value"] else "not relevant"
        flag = ", borderline" if a["borderline"] else ""
        body = textwrap.fill(a["rationale"], width=100, initial_indent="        ", subsequent_indent="        ")
        print(f"      judge ({verdict}{flag}):\n{body}")


def print_human_section(hc: HumanComparison, index: dict, judge_index: dict, titles: dict[str, str],
                        min_human: int) -> None:
    label = "relevance" if hc.task == "relevant" else "tags"
    extra = (f"; {len(hc.human_contested)} more where humans are tied" if hc.human_contested else "")
    if hc.n_human < min_human:
        print(f"  {label}: {hc.n_human} paper(s) with human gold{extra}; this section turns on at {min_human}.")
        return
    kappa = "undefined" if hc.kappa is None else f"{hc.kappa:.3f}"
    conf = hc.confusion()
    n = sum(conf.values())
    unit = "papers" if hc.task == "relevant" else "phrase decisions"
    agree = (conf[(True, True)] + conf[(False, False)]) / n if n else None
    print(f"  {label}: {hc.n_human} papers with human gold{extra}; compared on {n} {unit}: "
          f"agreement {_pct(agree)}, kappa {kappa}")
    if hc.judge_contested or hc.no_judge or hc.judge_not_relevant:
        print(f"    not compared: {len(hc.judge_contested)} judge-contested, {len(hc.no_judge)} not judged by this "
              f"version" + (f", {len(hc.judge_not_relevant)} the judge calls not relevant (no tags)"
                            if hc.judge_not_relevant else ""))
    print(f"    {'':18}{'judge yes':>10}{'judge no':>10}")
    for h, name in ((True, "human yes"), (False, "human no")):
        print(f"    {name:18}{conf[(h, True)]:>10}{conf[(h, False)]:>10}")
    if hc.task == "relevant" and hc.disagreements:
        print("    Disagreements (who is right under the rubric? a wrong judge or an unclear rubric?):")
        for aid in hc.disagreements:
            h, _ = hc.pairs[aid]
            print(f"    {_short(aid)}  human={'relevant' if h else 'not relevant'}  {titles.get(aid, '')}")
            humans = [a for a in index.get((aid, "relevant"), []) if a["labeller"]["kind"] == "human"]
            for a in latest_human_annotations(humans):
                verdict = "relevant" if a["value"] else "not relevant"
                body = textwrap.fill(a["rationale"] or "(no note)", width=100, initial_indent="        ",
                                     subsequent_indent="        ")
                print(f"      human {a['labeller']['id']} ({verdict}):\n{body}")
            _print_rationales(judge_index, aid)
    for aid, diff in hc.tag_diffs.items():
        print(f"    tags  {_short(aid)}  differ on: {', '.join(diff)}")


def print_confidence_check(cc: ConfidenceCheck) -> None:
    cells = cc.cells()
    n = len(cc.rows)
    kappa = "undefined" if cc.kappa is None else f"{cc.kappa:.3f}"
    au = "n/a" if cc.auroc is None else f"{cc.auroc:.2f}"
    print(f"  {cc.set_name} {cc.mode} ({cc.ts}), n={n}: kappa {kappa}, AUROC of low confidence for the flag {au}")
    print(f"    {'':24}{'conf < ' + f'{cc.threshold:g}':>12}{'conf >= ' + f'{cc.threshold:g}':>13}")
    for b, name in ((True, "judge borderline"), (False, "judge clear")):
        cnt = [len(cells[(b, lo)]) for lo in (True, False)]
        errs = []
        for lo in (True, False):
            wrong, scored = cc.error_rate(cells[(b, lo)])
            errs.append(f"{wrong}/{scored}" if scored else "-")
        print(f"    {name:24}{cnt[0]:>12}{cnt[1]:>13}    classifier errors {errs[0]:>6} | {errs[1]}")


def all_titles() -> dict[str, str]:
    titles: dict[str, str] = {}
    for path in sorted(SETS_DIR.glob("*.json")):
        titles.update(load_set(str(path))["titles"])
    return titles


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--labeller-id", default=JUDGE_MODEL)
    ap.add_argument("--prompt-sha", default=judge_prompt_sha(), help="Judge prompt version ('any': every version; gold-based sections use the newest)")
    ap.add_argument("--rubric-sha", default=rubric_sha(), help="Rubric version ('any': every version; gold-based sections use the newest)")
    ap.add_argument("--set", action="append", dest="sets", metavar="NAME",
                    help="Only papers in these eval sets (repeatable; default: every paper the judge labelled)")
    ap.add_argument("--vs-confidence", action="store_true",
                    help="Also compare the judge's borderline flag with classifier confidence (data/eval_runs.jsonl)")
    ap.add_argument("--conf-threshold", type=float, default=0.9, metavar="X",
                    help="Classifier confidence below this counts as low (default 0.9)")
    ap.add_argument("--min-human", type=int, default=30, metavar="N",
                    help="Papers with human gold a task needs before the judge-vs-human section reports on it")
    args = ap.parse_args()
    psha = None if args.prompt_sha == "any" else args.prompt_sha
    rsha = None if args.rubric_sha == "any" else args.rubric_sha

    annotations = load_annotations()
    keep = {aid for name in args.sets for aid in load_set(name)["aids"]} if args.sets else None
    version = [a for a in annotations if is_judge(a, args.labeller_id, psha, rsha)]
    judge = [a for a in version if keep is None or a["aid"] in keep]
    print(f"{BLUE}judge report:{RESET} {args.labeller_id} prompt_sha={psha or 'any'} rubric_sha={rsha or 'any'}"
          + (f", sets {', '.join(args.sets)}" if args.sets else ""))
    if not judge:
        print(f"{YELLOW}judge report:{RESET} no annotations from this judge version.")
        return 1
    titles = all_titles()
    judge_index = index_annotations(judge)
    judged = list(dict.fromkeys(a["aid"] for a in judge if a["task"] == "relevant"))
    n_rel = len([a for a in judge if a["task"] == "relevant"])
    print(f"  {len(judged)} papers, {n_rel} relevance judgments\n")

    sa = self_agreement(judge)
    print(f"{BLUE}1. Self-agreement{RESET} (sample 1 vs sample 2, same run)")
    kappa = "undefined" if sa.kappa is None else f"{sa.kappa:.3f}"
    print(f"  relevance: {sa.n_papers} papers, flip rate {_pct(sa.flip_rate)} ({len(sa.flips)}), kappa {kappa}")
    if sa.n_tag_papers:
        print(f"  tags (both samples relevant): {sa.n_tag_papers} papers, "
              f"{len(sa.tag_papers_differing)} with differing tags, "
              f"phrase flip rate {_pct(sa.tag_phrase_flips / sa.tag_phrases if sa.tag_phrases else None)}")
    for aid in sa.flips:
        print(f"    flip  {_short(aid)}  {titles.get(aid, '')[:90]}")

    legacy_index = index_annotations(judge + [a for a in annotations if is_legacy(a)])
    lc = compare_with_legacy(legacy_index, judged)
    print(f"\n{BLUE}2. Agreement with the legacy labels{RESET} (claude-unrecorded; not human labels)")
    agree = lc.n_agree / lc.n_compared if lc.n_compared else None
    print(f"  relevance: {lc.n_agree}/{lc.n_compared} agree ({_pct(agree)}); "
          f"{len(lc.judge_contested)} more where the judge's samples disagree")
    if lc.tag_phrases:
        print(f"  tags (both relevant): {lc.tag_agree}/{lc.tag_phrases} phrase decisions agree "
              f"({_pct(lc.tag_agree / lc.tag_phrases)}), {len(lc.tag_diffs)} papers differ")
    if lc.disagreements:
        print("  Disagreements (read the rationales: is the judge's call plausible under the rubric?):")
        for aid, legacy_v, _judge_v in lc.disagreements:
            print(f"    {_short(aid)}  legacy={'relevant' if legacy_v else 'not relevant'}  {titles.get(aid, '')}")
            _print_rationales(judge_index, aid)
    if lc.judge_contested:
        print("  Judge samples disagree (paper contested; legacy label shown):")
        for aid in lc.judge_contested:
            legacy = resolve_gold(legacy_index, aid, "relevant", "llm-only", tier="legacy")
            print(f"    {_short(aid)}  legacy={'relevant' if legacy.value else 'not relevant'}  {titles.get(aid, '')}")
            _print_rationales(judge_index, aid)
    for aid, diff in lc.tag_diffs.items():
        jt = resolve_gold(legacy_index, aid, "tags", "llm-only", tier="llm").value
        shown = ", ".join(f"{'+' if jt[p] else '-'}{p}" for p in diff)
        print(f"    tags  {_short(aid)}  judge vs legacy: {shown}")

    print(f"\n{BLUE}3. Canary{RESET} (always the whole set, whatever --set says)")
    canary_ok = True
    if (SETS_DIR / "canary.json").exists():
        cr = check_canary(index_annotations(version), load_set("canary"))
        canary_ok = not cr.misses
        colour = GREEN if cr.n and cr.passed == cr.n else YELLOW
        print(f"  {colour}{cr.passed}/{cr.n} as expected{RESET}"
              + (f", {len(cr.unjudged)} not judged by this version" if cr.unjudged else ""))
        for aid, stratum, said in cr.misses:
            print(f"    MISS  {_short(aid)}  expected {stratum}, judge: {said}  {titles.get(aid, '')}")
            _print_rationales(index_annotations(version), aid)
    else:
        print("  no evals/sets/canary.json")

    border = [a for a in judge if a["task"] == "relevant" and a["borderline"]]
    border_papers = {a["aid"] for a in border}
    print(f"\n{BLUE}4. Borderline{RESET}")
    print(f"  {len(border)}/{n_rel} judgments ({_pct(len(border) / n_rel)}) flagged borderline, "
          f"on {len(border_papers)} papers")
    print(f"\n{BLUE}5. Judge vs human{RESET} (human gold vs this judge version's gold)")
    humans = [a for a in annotations if a["labeller"]["kind"] == "human" and (keep is None or a["aid"] in keep)]
    human_index = index_annotations(humans + judge)
    human_aids = list(dict.fromkeys(a["aid"] for a in humans))
    for task in ("relevant", "tags"):
        print_human_section(compare_with_humans(human_index, human_aids, task), human_index, judge_index, titles,
                            args.min_human)

    if args.vs_confidence:
        print(f"\n{BLUE}6. Judge borderline vs classifier confidence{RESET} (run log; this judge version's flags "
              f"and gold, always on {', '.join(CONFIDENCE_SETS)}, whatever --set says)")
        run_log = REPO_ROOT / RUN_LOG_PATH
        records = ([json.loads(line) for line in run_log.read_text(encoding="utf-8").splitlines() if line.strip()]
                   if run_log.exists() else [])
        full_index = index_annotations(version)
        runs = latest_runs(records, CONFIDENCE_SETS)
        if not runs:
            print(f"  no eval_llm_classify runs of {', '.join(CONFIDENCE_SETS)} in {RUN_LOG_PATH}")
        for r in runs:
            print_confidence_check(confidence_check(r, full_index, args.conf_threshold))

    if not canary_ok:
        print(f"\n{YELLOW}judge report:{RESET} canary misses: the judge or the rubric needs a look (exit 2).")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
