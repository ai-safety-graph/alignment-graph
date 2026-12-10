# Eval labels

The committed label store for the offline evals (`scripts/eval_llm_classify.py`, `scripts/eval_filter.py`). It is kept apart from the git-ignored `data/` so labels can't be lost, and it records **who or what produced every label**.

It holds:

- **Sets** (`sets/<name>.json`) say *which papers* to score.
- **Annotations** (`labels/annotations.jsonl`) say *what someone judged* about a paper.
- **The rubric** (`rubric.md`) says what "relevant" and each tag mean.
- **Judge run records** (`labels/runs.jsonl`) say how each judge run was made and paid for.

A paper's label lives only in the annotations. So one paper can carry several judgments (two judge samples, a human review), and sets that share a paper share its labels.

## Rubric: `rubric.md`

`rubric.md` is the written definition of "AI-safety relevant" and of each topic tag. Human labellers and the LLM judge both work from it:
- general rules (contribution over keywords, training methods, deployment studies);
- rulings for the known grey zones (watermarking, generative-media safety, meta papers, safe RL, abstention);
- the meaning of `borderline`;
- one section per taxonomy tag.

Its version, `rubric_sha`, is the first 12 hex characters of a sha256 over the file (`_labels.rubric_sha()`). Every judge annotation records the version it was made under, and `--rubric-sha` on the eval scripts restricts gold to one version. Any edit, even whitespace, starts a new version, so change the rubric deliberately and in its own commit.

`tests/scripts/test_rubric.py` checks that the tag sections match `TAXONOMY` in `src/aisafety_pipeline/taxonomy.py`. The classifier's own prompt (`llm_classify.py`) is not generated from the rubric. Aligning the two is a prompt change, measured like any other.

## Sets: `sets/<name>.json`

```json
{
  "name": "llm-v1",
  "description": "What the set is for and where it came from",
  "sampling_frame": "Which papers it was drawn from, and how",
  "created": "2026-09-21T16:53:59Z",
  "aids": ["https://arxiv.org/abs/…", "…"],
  "strata": {"https://arxiv.org/abs/…": "<stratum>"},
  "titles": {"https://arxiv.org/abs/…": "<title, for display only>"}
}
```

`aids` are canonical arXiv abs URLs, the same as `papers.id`. `strata` may be empty when the sampling didn't record them. Sets answer different questions, so never pool two sets into one metric.

| Set | Papers | Scores |
|---|---|---|
| `llm-v1` | 50 | The LLM classifier, on relevance and tags. Legacy labels. |
| `relevance-v1` | 30 | The stage-2 centroid filter, on relevance. Legacy labels. |
| `canary` | 14 | The judge itself. Unambiguous papers whose expected answer is the stratum (`clear-safety` / `clear-unrelated`), not an annotation. `judge_report.py` requires 100% and exits 2 on a miss. Built by `scripts/make_canary_set.py`. |
| `random-relevant-v1` | 300 | Production precision: a random sample of `llm_relevant = true` (the 2026-12-07 prompt A/B's `setseed(0.42)` draw). Score the stored verdicts with `eval_llm_classify.py --stored`, or the current prompt live. |
| `random-rejected-v1` | 150 | Recall within the stage-2 frame: a seeded random sample of the papers the classifier rejected. Combine with `random-relevant-v1` only through the two frame sizes, never by pooling. |
| `borderline-v1` | 42 | Regression set of known hard cases (A/B flips, reason/verdict contradictions, untagged relevant papers, 2604.16224). Not random, so its numbers say nothing about production rates. |
| `review-split-v1` | 16 | Nothing: a **review queue**, not a set to score. The papers whose three classifier runs disagreed in Session D's 2026-12-10 `--repeats 3` runs (stratum = the set they split on), frozen from the git-ignored run log by `scripts/make_review_split_set.py`. `review_labels.py` offers them to humans right after the contested papers. |

`scripts/build_eval_set.py --as-of YYYY-MM-DD` builds the last three sets reproducibly: the DB frames are frozen at `--as-of`, random draws use `sha256(seed:aid)` order (`scripts/_sampling.py`), and `created` is the `--as-of` date, so a rebuild writes byte-identical files as long as no paper in a frame has been reclassified since (`--as-of` freezes the frames against new papers, not changed verdicts; the committed file is the record). `--check` rebuilds and compares without writing, and exits 1 on a difference or a missing file. A set file is never changed in place: to change a set, build a new version. These sets were committed unlabelled; `judge_labels.py` labels them.

## Annotations: `labels/annotations.jsonl`

The file is append-only, with one judgment per line. Never edit or delete a line. If a judgment changes, append a new one: a human's latest judgment replaces their earlier one.

```json
{"aid": "https://arxiv.org/abs/…", "task": "relevant", "value": true,
 "labeller": {"kind": "llm", "id": "claude-opus-5-5", "prompt_sha": "…", "rubric_sha": "…", "run_id": "…"},
 "rationale": "…", "borderline": false, "ts": "2026-12-08T12:00:00Z"}
```

- **`task`** is either `relevant` or `tags`:
  - For `relevant`, `value` is `true` or `false`.
  - For `tags`, `value` maps each taxonomy phrase the labeller **reviewed** to `true` or `false`. A phrase left out was not reviewed, and is not scored.
- **`labeller.kind`** is `llm` or `human`:
  - For an LLM judge, `id` is the model ID.
  - For a human, `id` is a handle.
- **`prompt_sha` and `rubric_sha`** record which judge prompt and which version of `evals/rubric.md` produced the label (`null` if unknown).
- **`run_id`** groups the annotations of one labelling run or session.
- **`"legacy": true`** marks the 111 annotations migrated from the old `data/*_eval_set.json` files by `scripts/migrate_eval_sets.py`: a relevance label for each of 80 papers, plus a tags label for the 31 of them labelled relevant. Claude made them, but nothing recorded the model, prompt or rubric (`labeller.id` is `claude-unrecorded`). They are **not** human labels.

## The Claude judge

`scripts/judge_labels.py` labels the papers of one or more sets with a Claude judge (`claude-opus-5-5`, effort `medium`) and appends `kind: llm` annotations here:

```
uv sync --extra judge                                    # the anthropic SDK
python scripts/judge_labels.py --set llm-v1 --dry-run    # cost estimate, no API call
python scripts/judge_labels.py --set llm-v1 --batch      # Message Batches API, half price
python scripts/judge_report.py                           # validate the judge
```

How it works:
- **Prompt.** The judge's system prompt is `rubric.md`, inside a short wrapper. It sees only the title and abstract, never the classifier's verdict.
- **Output.** It answers in the order `rationale`, `tags`, `relevant`, `borderline`.
- **Samples.** Each paper is judged twice in one run. Samples that disagree make the paper `contested`.
- **Tags.** A relevant sample also writes a `tags` annotation covering every taxonomy phrase.
- **Versions.** Every annotation records the model, the judge `prompt_sha` (wrapper, schema, model and effort) and the `rubric_sha`. Papers already judged by the same version are skipped.
- **Run records.** Each run appends a record to `labels/runs.jsonl` (usage, cost, errors and unwritten papers), so the store says how every label was paid for.

`scripts/judge_report.py` checks the judge without humans:
- self-agreement between its two samples (flip rate, Cohen's kappa);
- agreement with the legacy labels, listing every disagreement with the judge's rationales for a person to read;
- the canary set;
- the borderline rate;
- judge vs human, once enough human labels exist (see the gold policy below).

`--vs-confidence` adds a $0 check from the run log: on each Session C/D set's latest stored and live classifier run, does the judge's borderline flag line up with the classifier's `confidence < 0.9`? It prints the 2×2 table, kappa, the AUROC of low confidence for the flag, and the classifier's error rate per cell.

## Scoring the classifier: cache and repeats

`scripts/eval_llm_classify.py --set <name>` scores the classifier against a set's gold labels. Each run appends a record to `data/eval_runs.jsonl` (git-ignored).
- **Cache.** Live predictions are cached in `data/llm_cache/<model>/<prompt_sha>.jsonl` (git-ignored, `scripts/_llm_cache.py`), keyed by (model, prompt_sha, aid, repeat). Only cache misses call the API, and the run prints the hits and calls before it starts. A key is never overwritten.
- **Seeding.** `scripts/seed_llm_cache.py` copies the predictions of live runs already in the run log into the cache, each at the lowest free repeat for its paper. It is safe to re-run.
- **Repeats.** `--repeats N` takes N samples per paper. Metrics use repeat 0, so they mean the same as a single run. The run also reports the **flip rate**, the share of papers whose N verdicts disagree, and the repeat 0 vs 1 rate. With N ≥ 2 it compares two signals of the classifier's errors: run disagreement and the model's own `confidence`. The run log then gains `repeat_predictions`, `metrics.flip` and `metrics.error_signals`.
- **Stored verdicts.** `--stored` scores production's stored verdicts at no cost. It takes no `--repeats`.

## Comparing runs and the noise floor

`scripts/compare_runs.py --set <name> A B` compares two classifier runs paper by paper on **one** set. Sets are never pooled: a run-log record from another set, or from an older version of the set file, is refused. Each arm is one of these:
- `run:<line|ts>`: a schema-2+ record from the run log. `--list` shows them.
- `cache:<repeat>`: one cached repeat.
- `policy:<single|agree2|majority3|review2>`: an ask-twice policy over the cached repeats.
- `ab:<stored|old|new>`: the 2026-12-07 prompt A/B file.

The report covers the papers both arms scored:
- the verdict transitions and the flip rate;
- an **exact McNemar test** on correctness against gold;
- each arm's P/R/F1, with a **paired bootstrap 95% CI** for the change B − A.

It also shows the **noise floor**, the same prompt compared with itself: `--noise C D`, or by default cached repeats 0 and 1. A change matters only if it stands out from that noise.

**Two prompt variants live.** `--live REF_A REF_B` runs the classifier as it is at two git refs (or `worktree`) on the set. It goes through the cache, so only misses cost anything, and `--dry-run` prints the misses and the cost first. With `--repeats 2` it also gives variant A's noise floor.

**Don't use a stored verdict as the baseline on a set drawn by that verdict.** `random-relevant-v1` was sampled because production stored "relevant", so any fresh run flips papers only one way and looks more precise, even with no change at all. The script warns when this happens. Compare two fresh runs instead.

## Gold policy

`scripts/_labels.py` (`resolve_gold`, `resolve_set`) turns a paper's annotations into one gold label, using the policy chosen with `--gold-policy`:

| Policy | Gold label |
|---|---|
| `prefer-human` (default) | The human majority if any human labelled the paper, otherwise the LLM consensus |
| `human-only` | The human majority. Papers with no human label are unlabeled. |
| `llm-only` | The LLM consensus, ignoring humans |

How a consensus is reached:

- **LLM judges must agree unanimously.** Humans decide by strict majority, and a tie counts as a disagreement.
- **A disagreement makes the paper `contested`.** Contested papers are left out of scoring and counted in the eval header.
- **Tags are resolved one phrase at a time.** A phrase the labellers disagree on is left out, but the rest of the paper is still scored.
- **Tags follow the relevance label.** In `eval_llm_classify.py` (`resolve_tag_set`):
  - A paper whose relevance gold is "not relevant" has no tags to score, whatever older tag labels say.
  - Otherwise its tags come only from the same kind of labeller as its relevance gold (human, recorded judge or legacy). A human's relevance call is never paired with an LLM's tags. If that labeller gave no tags, the paper's tags are unlabeled.
- **Only the newest judge version counts.** A judge version is its (model, `prompt_sha`, `rubric_sha`). When a paper has recorded judge labels from several versions, only the newest version votes: the one with the latest `ts`, which a judge run sets to its start time (a batch's submit time), with a tie going to the version appended later. The older labels stay in the store as history. So editing the rubric and re-judging a paper settles it under the new rubric, even if the old samples were split. With two judge models, whichever ran last wins.
- **Recorded LLM judges outrank legacy labels.** Legacy labels are used only when no recorded judge has labelled the paper, so a judge that disagrees with a legacy label doesn't make the paper contested.
- **`rubric_sha` can restrict the LLM pool.** If a `rubric_sha` is given, only LLM annotations made under that rubric count (and among them the newest model and prompt version), which excludes the legacy labels.

The gold label's **source** is one of `human`, `llm-consensus` (two or more agreeing LLM annotations), `llm-single` or `legacy`. Each eval prints the count of each source, for example:

```
gold (relevant, prefer-human): 0 human, 50 legacy, 0 contested
```

The run log records these counts, plus the judges behind the gold (`gold_judges`: labeller id and rubric_sha per task), so a metric always says what kind of label it was scored against. Against LLM labels, a metric measures agreement with the judge, not accuracy, and the eval scripts say so, e.g. `metrics below are agreement with judge claude-opus-5-5 under rubric be961369b4bb, not accuracy`.

**Human and LLM gold are never pooled.** Under `prefer-human`, once a set has both, `eval_llm_classify.py` and `eval_filter.py` print one block of metrics on human gold and one on LLM gold, each with its paper count. The run log keeps the pooled numbers in `metrics` (so older records stay comparable) and adds `metrics_by_gold: {human, llm}`. `compare_runs.py` refuses mixed gold: pass `--gold-policy human-only` or `llm-only`.

**Judge vs human.** `judge_report.py` section 5 compares human gold with the judge's, per task: Cohen's kappa, a confusion table, and every relevance disagreement with both sides' rationales. It reports once a task has 30 papers with human gold (`--min-human`); before that it only counts them.

## How to contribute labels

Human labels outrank every LLM label under the default `prefer-human` policy, so a few dozen careful ones go a long way. You need no ML background: you judge each paper from its title and abstract against `rubric.md`. Pick a handle (letters, digits, `.`, `_`, `-`) and use it every time; it is recorded on each label.

**If you run the repo: `scripts/review_labels.py`.**

```
python scripts/review_labels.py --labeller <handle>                          # the whole queue
python scripts/review_labels.py --labeller <handle> --set borderline-v1 --limit 20
```

- **Blind.** Each paper shows the title, the abstract and the rubric's definition of relevance (`r` prints the general rules and grey-zone rulings). You answer relevant y/n, borderline y/N, the tags if relevant, and an optional note. Only after your answer is saved does it show what the judge said and why, and which queue bucket the paper came from (the bucket says what the judge did, so it stays hidden until then).
- **Queue.** Papers come in this order, skipping any you have already judged: `contested` (the judge's samples disagree, or humans are tied), `classifier-split` (repeated classifier runs disagreed: `sets/review-split-v1.json`), `judge-borderline` (the judge flagged it), then `random`. Over all sets except the canary that is 8, 16, 216 and about 330 papers (2026-12-10). The first two buckets are the most informative labels per minute.
- **Stopping.** `q`, Ctrl-C or Ctrl-D quit at any point. Each paper is written as soon as you answer its last question, so every finished paper is kept; quitting at the note prompt saves the current paper first.
- **Changing your mind.** `c` after the reveal records a new judgment, noted `[revised after seeing the judge]`. Nothing is ever edited: your latest judgment of a paper counts.
- It reads titles and abstracts from the database (read-only; `--db` takes a DSN) and makes no API calls.

**If you don't run the repo: a CSV.** A maintainer exports your queue, you fill in a spreadsheet, and the maintainer imports it:

```
python scripts/review_labels.py --labeller <handle> --limit 50 --export-csv <handle>.csv
#   -> <handle>.csv and <handle>.instructions.md (rubric + numbered tags); send both
python scripts/review_labels.py --labeller <handle> --import-csv <handle>.csv
```

- The CSV (UTF-8 with a byte-order mark, for Excel) holds `aid, title, abstract, rubric_sha` and four columns to fill: `relevant` (y/n; blank skips the paper), `borderline` (y or blank), `tags` (tag numbers or exact phrases separated by `;`, or `none`; only when relevant) and `notes`. It contains no judge output and no queue buckets. Save it back as "CSV UTF-8".
- Import checks every row first: each aid must be in the given sets (`--set`, default every set but the canary), each tag must be a taxonomy tag, answers must be well formed, and `rubric_sha` must still be a 12-character hex version. Empty rows are ignored. Any error rejects the whole file and writes nothing.
- Import is idempotent. Importing the same file twice writes nothing; a changed answer is appended as a newer judgment.

**After either route,** commit `evals/labels/annotations.jsonl`. A human label takes effect in every set that holds the paper, at once, under `prefer-human`.

**Older builders.** `scripts/build_llm_eval_set.py` and `scripts/build_relevance_eval_set.py` also write human labels, on papers sampled fresh from the database rather than on the eval sets (`--labeller <handle> --n 20 [--set <name>]`). `--set` adds the papers you reviewed to that set.
