#!/usr/bin/env python3
"""
Label eval-set papers with a Claude judge, under the written rubric
(evals/rubric.md), and append the judgments to the committed label store
(evals/labels/annotations.jsonl) as `kind: llm` annotations with full
provenance: model, judge prompt version (`prompt_sha`), rubric version
(`rubric_sha`) and `run_id`.

The judge sees only a paper's title and abstract, never the production
classifier's verdict, so it can't anchor on it. It writes its rationale
first, then tags, then the verdict, then a `borderline` flag.

Each paper is judged `--samples` times (default 2) as independent calls in
one run. If the samples disagree, the store holds both, and the gold policy
(scripts/_labels.py) resolves the paper as `contested`. A paper is written
only once every one of its samples has succeeded, so a refusal or error
never leaves a lone sample behind.

Every call spends Anthropic API budget. Check the estimate with --dry-run
first (it reads paper text from the DB but makes no API call).

Usage:
    python scripts/judge_labels.py --set llm-v1 --dry-run
    python scripts/judge_labels.py --set llm-v1 --limit 3
    python scripts/judge_labels.py --set llm-v1 --set relevance-v1 --batch
    python scripts/judge_labels.py --collect msgbatch_...   # after an interrupted --batch

Papers already judged by the same (model, prompt_sha, rubric_sha) are
skipped unless --force. Each run appends one record to
evals/labels/runs.jsonl (usage, cost, errors). Needs the `judge` extra
(`uv sync --extra judge`) and ANTHROPIC_API_KEY (or an `ant auth login`
profile).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import secrets
import sys
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent.parent / ".env", override=False)
except ImportError:
    pass

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from _eval_common import BLUE, GREEN, RESET, YELLOW, truncate  # noqa: E402
from _labels import (  # noqa: E402
    ANNOTATIONS_PATH,
    EVALS_DIR,
    REPO_ROOT,
    RUBRIC_PATH,
    append_annotations,
    load_annotations,
    load_set,
    make_annotation,
    now_ts,
    rubric_sha,
)

from aisafety_pipeline.llm_classify import build_user_message  # noqa: E402
from aisafety_pipeline.taxonomy import TAXONOMY  # noqa: E402

JUDGE_MODEL = "claude-opus-5-5"
# Opus 5.5 always thinks; effort is the only control. Set explicitly: the
# model's default could change, and effort shapes the verdicts.
JUDGE_EFFORT = "medium"
# Thinking counts toward max_tokens, so leave room well beyond the JSON.
MAX_TOKENS = 8000

RUNS_PATH = EVALS_DIR / "labels" / "runs.jsonl"
BATCH_DIR = REPO_ROOT / "data" / "judge_batches"

JUDGE_WRAPPER = """\
You are labelling arXiv papers for an evaluation set of an AI-safety research corpus. Your labels are used as reference answers, so apply the rubric below exactly as written. Where it gives a grey-zone ruling, follow the ruling even if you would personally decide otherwise.

For each paper you see only its title and abstract. Respond with one JSON object, fields in this order:
- "rationale": two to four sentences that state the paper's main contribution and weigh it against the rubric, naming the rule or grey-zone ruling that decides the case.
- "tags": the rubric's tags that fit the main contribution, spelled exactly as in the rubric. Use an empty list if the paper is not relevant or no tag fits.
- "relevant": true or false. It must follow from the rationale.
- "borderline": true if a careful reader following this rubric could reasonably decide the other way, as the rubric defines it; otherwise false.

<rubric>
{rubric}
</rubric>"""

# Property order is part of the prompt: structured outputs are generated in
# schema order, so the rationale is written before the verdict.
JUDGE_SCHEMA = {
    "type": "object",
    "properties": {
        "rationale": {"type": "string"},
        "tags": {"type": "array", "items": {"type": "string", "enum": list(TAXONOMY)}},
        "relevant": {"type": "boolean"},
        "borderline": {"type": "boolean"},
    },
    "required": ["rationale", "tags", "relevant", "borderline"],
    "additionalProperties": False,
}

# USD per million tokens for JUDGE_MODEL (claude-opus-5-5). Cache writes
# cost 1.25x input; the Batch API halves everything.
PRICE_INPUT = 4.00
PRICE_OUTPUT = 20.00
PRICE_CACHE_READ = 0.20
CACHE_WRITE_FACTOR = 1.25
BATCH_DISCOUNT = 0.5

# Offline estimate only: characters per token, and output tokens per call
# (thinking at medium effort plus the JSON). Calibrated 2026-12-09: about 200
# per call on 6 calls (judge-20261209T232206Z-9335ac); 300 leaves a margin.
CHARS_PER_TOKEN = 3.5
ASSUMED_OUTPUT_TOKENS = 300


def judge_prompt_sha(model: str = JUDGE_MODEL, effort: str = JUDGE_EFFORT) -> str:
    """Version of everything that shapes a judgment besides the rubric: the
    wrapper text, the per-paper user message template (shared with the
    classifier, so a change there must change this too), the output schema
    (key order kept, since it is part of the prompt), the model and the
    effort. The rubric is versioned separately as rubric_sha."""
    payload = json.dumps(
        {"wrapper": JUDGE_WRAPPER, "user": build_user_message("{title}", "{abstract}"),
         "schema": JUDGE_SCHEMA, "model": model, "effort": effort},
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def build_system(rubric_text: str) -> list[dict]:
    """The system prompt: the wrapper with the rubric inlined. Byte-identical
    across a run, so it is marked for prompt caching."""
    return [{"type": "text", "text": JUDGE_WRAPPER.format(rubric=rubric_text.strip()),
             "cache_control": {"type": "ephemeral"}}]


def build_params(title: str, abstract: str, system: list[dict], *, model: str = JUDGE_MODEL,
                 effort: str = JUDGE_EFFORT) -> dict:
    """The Messages API request body, shared by the direct and Batch paths."""
    return {
        "model": model,
        "max_tokens": MAX_TOKENS,
        "system": system,
        "messages": [{"role": "user", "content": build_user_message(title, abstract)}],
        "output_config": {"effort": effort, "format": {"type": "json_schema", "schema": JUDGE_SCHEMA}},
    }


# --- parsing -------------------------------------------------------------------


class JudgeError(Exception):
    """A call that produced no usable judgment. `kind` is one of refusal,
    max_tokens, parse or api."""

    def __init__(self, kind: str, detail: str):
        super().__init__(f"{kind}: {detail}")
        self.kind = kind
        self.detail = detail


@dataclass
class Judgment:
    rationale: str
    tags: list[str]
    relevant: bool
    borderline: bool


def parse_judgment(message) -> Judgment:
    """A Judgment from a Messages API response (or a Batch result's message)."""
    stop = getattr(message, "stop_reason", None)
    if stop == "refusal":
        details = getattr(message, "stop_details", None)
        category = getattr(details, "category", None) if details else None
        raise JudgeError("refusal", f"category={category}")
    if stop == "max_tokens":
        raise JudgeError("max_tokens", f"hit max_tokens={MAX_TOKENS}")
    text = next((b.text for b in message.content if getattr(b, "type", None) == "text"), None)
    if text is None:
        raise JudgeError("parse", f"no text block (stop_reason={stop})")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise JudgeError("parse", f"invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise JudgeError("parse", "response is not a JSON object")
    missing = {"rationale", "tags", "relevant", "borderline"} - data.keys()
    if missing:
        raise JudgeError("parse", f"missing field(s) {sorted(missing)}")
    if not isinstance(data["rationale"], str) or not data["rationale"].strip():
        raise JudgeError("parse", "rationale must be a non-empty string")
    for key in ("relevant", "borderline"):
        if not isinstance(data[key], bool):
            raise JudgeError("parse", f"{key} must be a boolean, got {data[key]!r}")
    tags = data["tags"]
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        raise JudgeError("parse", f"tags must be a list of strings, got {tags!r}")
    unknown = [t for t in tags if t not in TAXONOMY]
    if unknown:
        # Structured outputs enforce the enum; seeing this means the schema
        # wasn't applied, so don't trust the rest either.
        raise JudgeError("parse", f"tags outside the taxonomy: {unknown}")
    return Judgment(data["rationale"].strip(), list(dict.fromkeys(tags)), data["relevant"], data["borderline"])


def to_annotations(aid: str, j: Judgment, *, run_id: str, model: str, prompt_sha: str,
                   rubric_sha_: str, ts: str | None = None) -> list[dict]:
    """The annotations for one judged sample: always a `relevant` one, plus
    a `tags` one when the judge says relevant. The tags value covers every
    taxonomy phrase, because the judge reviewed all of them. A not-relevant
    verdict gets no tags annotation (there are no tags to score)."""
    kw = {"kind": "llm", "labeller_id": model, "run_id": run_id, "prompt_sha": prompt_sha,
          "rubric_sha": rubric_sha_, "rationale": j.rationale, "borderline": j.borderline, "ts": ts}
    out = [make_annotation(aid, "relevant", j.relevant, **kw)]
    if j.relevant:
        chosen = set(j.tags)
        out.append(make_annotation(aid, "tags", {p: p in chosen for p in TAXONOMY}, **kw))
    return out


# --- selection and cost --------------------------------------------------------


def judged_aids(annotations: list[dict], model: str, prompt_sha: str, rubric_sha_: str) -> set[str]:
    """Aids that already have a relevance judgment from this exact judge
    version (model, judge prompt and rubric)."""
    return {a["aid"] for a in annotations
            if a["task"] == "relevant" and a["labeller"]["kind"] == "llm"
            and a["labeller"]["id"] == model and a["labeller"].get("prompt_sha") == prompt_sha
            and a["labeller"].get("rubric_sha") == rubric_sha_}


def select_aids(aids: list[str], annotations: list[dict], *, model: str, prompt_sha: str, rubric_sha_: str,
                force: bool = False, limit: int | None = None) -> tuple[list[str], list[str]]:
    """(to judge, skipped as already judged). Duplicates across sets are
    judged once, in first-seen order. `limit` applies after skipping."""
    seen: set[str] = set()
    unique = [a for a in aids if not (a in seen or seen.add(a))]
    done = set() if force else judged_aids(annotations, model, prompt_sha, rubric_sha_)
    todo = [a for a in unique if a not in done]
    skipped = [a for a in unique if a in done]
    if limit is not None:
        todo = todo[:limit]
    return todo, skipped


@dataclass
class Usage:
    input: int = 0
    cache_write: int = 0
    cache_read: int = 0
    output: int = 0

    def add(self, u) -> None:
        """Add a Messages API `usage` object (missing fields count as 0)."""
        self.input += getattr(u, "input_tokens", 0) or 0
        self.cache_write += getattr(u, "cache_creation_input_tokens", 0) or 0
        self.cache_read += getattr(u, "cache_read_input_tokens", 0) or 0
        self.output += getattr(u, "output_tokens", 0) or 0

    def cost(self, *, batch: bool = False) -> float:
        usd = (self.input * PRICE_INPUT + self.cache_write * PRICE_INPUT * CACHE_WRITE_FACTOR
               + self.cache_read * PRICE_CACHE_READ + self.output * PRICE_OUTPUT) / 1_000_000
        return usd * (BATCH_DISCOUNT if batch else 1.0)


def estimate_usage(system_text: str, texts: list[tuple[str, str]], samples: int, *, cached: bool,
                   output_tokens: int = ASSUMED_OUTPUT_TOKENS) -> Usage:
    """An offline estimate. With `cached` (direct calls, made one after
    another) the system prompt is written to the cache once and read on
    every later call. Without it (the Batch API, where caching is
    best-effort) every call pays the full system prompt: an upper bound."""
    sys_tokens = round(len(system_text) / CHARS_PER_TOKEN)
    n_calls = len(texts) * samples
    u = Usage()
    for title, abstract in texts:
        u.input += round((len(build_user_message(title, abstract)) / CHARS_PER_TOKEN + 10) * samples)
    u.output = output_tokens * n_calls
    if cached and n_calls:
        u.cache_write = sys_tokens
        u.cache_read = sys_tokens * (n_calls - 1)
    else:
        u.input += sys_tokens * n_calls
    return u


def fmt_usd(x: float) -> str:
    return f"${x:.2f}" if x >= 0.01 else f"${x:.4f}"


# --- run bookkeeping -------------------------------------------------------------


def new_run_id(now: datetime | None = None) -> str:
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    return f"judge-{stamp}-{secrets.token_hex(3)}"


def complete_papers(results: dict[str, list], samples: int) -> tuple[dict[str, list[Judgment]], list[str]]:
    """Split per-paper sample results into papers whose every sample
    succeeded and papers left incomplete (one or more samples failed or
    never ran). Only complete papers are written."""
    ok = {aid: js for aid, js in results.items() if len(js) == samples and all(isinstance(j, Judgment) for j in js)}
    return ok, [aid for aid in results if aid not in ok]


def write_run(*, run_id: str, ok: dict[str, list[Judgment]], meta: dict, usage: Usage, batch: bool,
              errors: list[dict], incomplete: list[str], annotations_path: Path = ANNOTATIONS_PATH,
              runs_path: Path = RUNS_PATH) -> dict:
    """Append the run's annotations and its run record. Returns the record.

    Refuses if the store already holds annotations of this run_id, so a
    batch collected twice (two terminals, or a crash between the two
    appends below) can never write its labels twice.

    Every annotation of the run is stamped with the run's start time
    (`meta["started"]`, the submit time for a batch), not the write time:
    gold resolution ranks judge versions by `ts`, so a batch collected late
    must not outrank a newer run."""
    if any(a["labeller"]["run_id"] == run_id for a in load_annotations(annotations_path)):
        raise SystemExit(f"judge: run {run_id} is already in {annotations_path.name}; not writing it again.")
    records = []
    for aid, judgments in ok.items():
        for j in judgments:
            records.extend(to_annotations(aid, j, run_id=run_id, model=meta["model"],
                                          prompt_sha=meta["prompt_sha"], rubric_sha_=meta["rubric_sha"],
                                          ts=meta.get("started")))
    append_annotations(records, annotations_path)
    record = {
        "run_id": run_id,
        "ts": now_ts(),
        **meta,
        "mode": "batch" if batch else "direct",
        "n_papers_written": len(ok),
        "n_annotations": len(records),
        "incomplete": incomplete,
        "errors": errors,
        "usage": asdict(usage),
        "cost_usd": round(usage.cost(batch=batch), 4),
    }
    runs_path.parent.mkdir(parents=True, exist_ok=True)
    with runs_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return record


def batch_collected(run_id: str, annotations_path: Path = ANNOTATIONS_PATH, runs_path: Path = RUNS_PATH) -> bool:
    """Whether a run's results are already in the store (annotations or
    run record): the annotations are authoritative."""
    if any(a["labeller"]["run_id"] == run_id for a in load_annotations(annotations_path)):
        return True
    return runs_path.exists() and any(json.loads(line).get("run_id") == run_id
                                      for line in runs_path.read_text(encoding="utf-8").splitlines() if line.strip())


def pending_batch_aids(model: str, prompt_sha: str, rubric_sha_: str, batch_dir: Path = BATCH_DIR,
                       annotations_path: Path = ANNOTATIONS_PATH, runs_path: Path = RUNS_PATH) -> dict[str, str]:
    """aid -> batch id for papers in submitted batches of this judge
    version that haven't been collected yet, so a re-run doesn't pay for
    them twice. Collect those batches with --collect instead."""
    out: dict[str, str] = {}
    if not batch_dir.exists():
        return out
    for path in sorted(batch_dir.glob("*.json")):
        m = json.loads(path.read_text(encoding="utf-8"))
        meta = m["meta"]
        if (meta["model"], meta["prompt_sha"], meta["rubric_sha"]) != (model, prompt_sha, rubric_sha_):
            continue
        if batch_collected(m["run_id"], annotations_path, runs_path):
            continue
        for aid in m["custom_ids"].values():
            out[aid] = m["batch_id"]
    return out


def summarize(ok: dict[str, list[Judgment]]) -> str:
    n = len(ok)
    flips = sum(1 for js in ok.values() if len({j.relevant for j in js}) > 1)
    rel = sum(1 for js in ok.values() if all(j.relevant for j in js))
    border = sum(1 for js in ok.values() if any(j.borderline for j in js))
    return f"{n} papers: {rel} relevant in every sample, {flips} with samples disagreeing, {border} flagged borderline"


# --- API calls -------------------------------------------------------------------


def _client():
    try:
        import anthropic
    except ImportError:
        print(f"{YELLOW}judge:{RESET} the anthropic SDK is missing; run `uv sync --extra judge`.")
        sys.exit(1)
    return anthropic.Anthropic(max_retries=5)


def run_direct(client, todo: list[str], texts: dict[str, tuple[str, str]], system: list[dict], samples: int,
               usage: Usage, errors: list[dict]) -> dict[str, list]:
    """Judge each paper `samples` times with direct calls. Stops early on
    Ctrl-C, keeping what finished."""
    try:
        from anthropic import APIError as api_errors
    except ImportError:  # unit tests run without the judge extra
        api_errors = ()

    results: dict[str, list] = {}
    try:
        for i, aid in enumerate(todo, 1):
            title, abstract = texts[aid]
            results[aid] = []
            for s in range(samples):
                params = build_params(title, abstract, system)
                try:
                    msg = client.messages.create(**params)
                    usage.add(msg.usage)
                    results[aid].append(parse_judgment(msg))
                except JudgeError as exc:
                    errors.append({"aid": aid, "sample": s, "kind": exc.kind, "detail": exc.detail})
                    results[aid].append(exc)
                except api_errors as exc:
                    errors.append({"aid": aid, "sample": s, "kind": "api", "detail": str(exc)[:300]})
                    results[aid].append(JudgeError("api", str(exc)))
            verdicts = " ".join(("R" if r.relevant else "-") + ("?" if r.borderline else "")
                                if isinstance(r, Judgment) else "E" for r in results[aid])
            print(f"  [{i}/{len(todo)}] {verdicts:<8} {truncate(title, 90)}")
    except KeyboardInterrupt:
        print(f"\n{YELLOW}judge:{RESET} interrupted; writing the papers that finished.")
    return results


def submit_batch(client, todo: list[str], texts: dict[str, tuple[str, str]], system: list[dict], samples: int,
                 run_id: str, meta: dict) -> str:
    from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
    from anthropic.types.messages.batch_create_params import Request

    custom_ids: dict[str, str] = {}
    requests = []
    for i, aid in enumerate(todo):
        title, abstract = texts[aid]
        for s in range(samples):
            cid = f"p{i}-s{s}"
            custom_ids[cid] = aid
            requests.append(Request(custom_id=cid,
                                    params=MessageCreateParamsNonStreaming(**build_params(title, abstract, system))))
    batch = client.messages.batches.create(requests=requests)
    BATCH_DIR.mkdir(parents=True, exist_ok=True)
    manifest = {"batch_id": batch.id, "run_id": run_id, "created": now_ts(), "meta": meta,
                "samples": samples, "custom_ids": custom_ids}
    (BATCH_DIR / f"{batch.id}.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"{BLUE}judge:{RESET} submitted batch {batch.id} ({len(requests)} requests); "
          f"manifest in {BATCH_DIR.relative_to(REPO_ROOT)}/")
    return batch.id


def collect_batch(client, batch_id: str, poll_sec: int = 30) -> tuple[dict, dict[str, list], Usage, list[dict]]:
    path = BATCH_DIR / f"{batch_id}.json"
    if not path.exists():
        print(f"{YELLOW}judge:{RESET} no manifest {path}; was the batch submitted from this checkout?")
        sys.exit(1)
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if batch_collected(manifest["run_id"]):
        print(f"{YELLOW}judge:{RESET} batch {batch_id} (run {manifest['run_id']}) was already collected.")
        sys.exit(1)

    while True:
        b = client.messages.batches.retrieve(batch_id)
        if b.processing_status == "ended":
            break
        c = b.request_counts
        print(f"{BLUE}judge:{RESET} batch {b.processing_status}: {c.processing} processing, "
              f"{c.succeeded} succeeded, {c.errored} errored (Ctrl-C and --collect {batch_id} later is safe)")
        time.sleep(poll_sec)

    cids = manifest["custom_ids"]
    samples = manifest["samples"]
    by_aid: dict[str, list] = {aid: [None] * samples for aid in dict.fromkeys(cids.values())}
    usage = Usage()
    errors: list[dict] = []
    for res in client.messages.batches.results(batch_id):
        aid = cids[res.custom_id]
        s = int(res.custom_id.rsplit("-s", 1)[1])
        if res.result.type == "succeeded":
            usage.add(res.result.message.usage)
            try:
                by_aid[aid][s] = parse_judgment(res.result.message)
            except JudgeError as exc:
                errors.append({"aid": aid, "sample": s, "kind": exc.kind, "detail": exc.detail})
        else:
            errors.append({"aid": aid, "sample": s, "kind": "api", "detail": f"batch result {res.result.type}"})
    results = {aid: [j for j in js if j is not None] for aid, js in by_aid.items()}
    return manifest, results, usage, errors


# --- CLI -------------------------------------------------------------------------


def fetch_texts(aids: list[str], db: str | None) -> dict[str, tuple[str, str]]:
    from aisafety_pipeline.db import connect

    conn = connect(db)
    try:
        rows = conn.execute("SELECT id, title, summary FROM papers WHERE id = ANY(%s)", (aids,)).fetchall()
    finally:
        conn.close()
    return {r["id"]: (r["title"], r["summary"] or "") for r in rows}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--set", action="append", dest="sets", metavar="NAME",
                    help="Eval set to judge (repeatable); its papers are judged once even if sets overlap")
    ap.add_argument("--limit", type=int, default=None, help="Judge at most N papers (after skipping judged ones)")
    ap.add_argument("--samples", type=int, default=2, help="Independent judgments per paper (default: 2)")
    ap.add_argument("--dry-run", action="store_true", help="Estimate the cost and stop; no API call")
    ap.add_argument("--batch", action="store_true", help="Use the Message Batches API (half price, slower)")
    ap.add_argument("--collect", metavar="BATCH_ID", help="Collect a submitted batch and write its labels")
    ap.add_argument("--force", action="store_true", help="Judge papers this judge version already labelled")
    ap.add_argument("--db", default=None, help="PostgreSQL DSN; defaults to $DATABASE_URL")
    args = ap.parse_args()

    if args.collect:
        client = _client()
        manifest, results, usage, errors = collect_batch(client, args.collect)
        ok, incomplete = complete_papers(results, manifest["samples"])
        record = write_run(run_id=manifest["run_id"], ok=ok, meta={**manifest["meta"], "batch_id": args.collect},
                           usage=usage, batch=True, errors=errors, incomplete=incomplete)
        print(f"{GREEN}judge:{RESET} {summarize(ok)}")
        print(f"{GREEN}judge:{RESET} wrote {record['n_annotations']} annotations; cost {fmt_usd(record['cost_usd'])}; "
              f"{len(errors)} error(s), {len(incomplete)} paper(s) left unwritten")
        return 0

    if not args.sets:
        ap.error("give at least one --set (or --collect BATCH_ID)")
    if args.samples < 1:
        ap.error("--samples must be at least 1")

    model, effort = JUDGE_MODEL, JUDGE_EFFORT
    prompt_sha, rsha = judge_prompt_sha(model, effort), rubric_sha()
    all_aids = [aid for name in args.sets for aid in load_set(name)["aids"]]
    pending = {} if args.force else pending_batch_aids(model, prompt_sha, rsha)
    if pending:
        print(f"{YELLOW}judge:{RESET} {len(pending)} paper(s) are in uncollected batch(es) "
              f"{', '.join(sorted(set(pending.values())))}; skipping them (collect with --collect BATCH_ID)")
    todo, skipped = select_aids([a for a in all_aids if a not in pending], load_annotations(), model=model,
                                prompt_sha=prompt_sha, rubric_sha_=rsha, force=args.force, limit=args.limit)
    print(f"{BLUE}judge:{RESET} {model} effort={effort} prompt_sha={prompt_sha} rubric_sha={rsha}")
    print(f"{BLUE}judge:{RESET} sets {', '.join(args.sets)}: {len(todo)} to judge, "
          f"{len(skipped)} already judged by this version (--force to redo)")
    if not todo:
        return 0

    texts = fetch_texts(todo, args.db)
    missing = [aid for aid in todo if aid not in texts]
    if missing:
        print(f"{YELLOW}judge:{RESET} {len(missing)} paper(s) not in `papers`, skipping: {missing[:3]}")
        todo = [aid for aid in todo if aid in texts]

    system = build_system(RUBRIC_PATH.read_text(encoding="utf-8"))
    paper_texts = [texts[a] for a in todo]
    direct = estimate_usage(system[0]["text"], paper_texts, args.samples, cached=True).cost()
    batch = estimate_usage(system[0]["text"], paper_texts, args.samples, cached=False).cost(batch=True)
    print(f"{BLUE}judge:{RESET} estimate for {len(todo)} papers x {args.samples} samples, assuming "
          f"{ASSUMED_OUTPUT_TOKENS} output tokens per call: ~{fmt_usd(direct)} direct (system prompt cached), "
          f"at most ~{fmt_usd(batch)} via --batch")
    if args.dry_run:
        return 0

    run_id = new_run_id()
    meta = {"model": model, "effort": effort, "prompt_sha": prompt_sha, "rubric_sha": rsha, "started": now_ts(),
            "sets": args.sets, "samples": args.samples, "limit": args.limit, "n_papers": len(todo)}
    client = _client()
    if args.batch:
        batch_id = submit_batch(client, todo, texts, system, args.samples, run_id, meta)
        manifest, results, usage, errors = collect_batch(client, batch_id)
        ok, incomplete = complete_papers(results, args.samples)
        record = write_run(run_id=run_id, ok=ok, meta={**meta, "batch_id": batch_id}, usage=usage, batch=True,
                           errors=errors, incomplete=incomplete)
    else:
        usage, errors = Usage(), []
        results = run_direct(client, todo, texts, system, args.samples, usage, errors)
        ok, incomplete = complete_papers(results, args.samples)
        incomplete += [aid for aid in todo if aid not in results]
        record = write_run(run_id=run_id, ok=ok, meta=meta, usage=usage, batch=False, errors=errors,
                           incomplete=incomplete)

    print(f"\n{GREEN}judge:{RESET} run {run_id}: {summarize(ok)}")
    print(f"{GREEN}judge:{RESET} tokens(input={usage.input} cache_write={usage.cache_write} "
          f"cache_read={usage.cache_read} output={usage.output}) cost={fmt_usd(record['cost_usd'])}")
    if errors or incomplete:
        print(f"{YELLOW}judge:{RESET} {len(errors)} error(s); {len(incomplete)} paper(s) not written: "
              + "; ".join(f"{e['aid'].rsplit('/', 1)[-1]} {e['kind']}" for e in errors[:5]))
    print(f"{GREEN}judge:{RESET} wrote {record['n_annotations']} annotations to "
          f"{ANNOTATIONS_PATH.relative_to(REPO_ROOT)}; run record in {RUNS_PATH.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
