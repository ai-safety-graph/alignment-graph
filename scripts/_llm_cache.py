"""
Prediction cache for the LLM classifier evals, so re-scoring a paper never
pays for the same API call twice.

A cached prediction is keyed by (model, prompt_sha, aid, repeat). `repeat`
counts independent samples of the same prompt on the same paper (0, 1, 2,
...), which is what `eval_llm_classify.py --repeats N` and the ask-twice
policies in `compare_runs.py` read. A key is written once and never
overwritten, so repeat r is always the same sample.

Layout: data/llm_cache/<model>/<prompt_sha>.jsonl (git-ignored), one
append-only JSON line per prediction:

    {"aid": ..., "repeat": 0, "prediction": {"relevant", "tags", "confidence", "reason"},
     "usage": {"prompt", "cached", "completion"} | null, "ts": ..., "source": "api" | "run-log:<ts>"}

Stdlib only, like _eval_common.py and _labels.py.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from _labels import REPO_ROOT, now_ts

CACHE_ROOT = REPO_ROOT / "data" / "llm_cache"

# Rough cost of one live classifier call, for the estimate printed before a
# run: Session C's live runs cost $0.1607 for 484 calls (2026-12-10).
EST_USD_PER_CALL = 0.00034

PREDICTION_KEYS = ("relevant", "tags", "confidence", "reason")

def _safe(part: str) -> str:
    """A model name or sha as a single path component. Percent-encoding is
    one-to-one, so two distinct names never share a cache file."""
    if not part or part in (".", ".."):
        raise ValueError(f"bad cache key part {part!r}")
    return quote(part, safe="")


def _prediction(pred: dict) -> dict:
    """The cached fields of a prediction, nothing else (a stored-run
    prediction also carries prompt_sha/model, which the key holds)."""
    return {k: pred.get(k) for k in PREDICTION_KEYS}


class LlmCache:
    def __init__(self, root: Path = CACHE_ROOT):
        self.root = Path(root)
        self._tables: dict[tuple[str, str], dict[tuple[str, int], dict]] = {}

    def path(self, model: str, sha: str) -> Path:
        return self.root / _safe(model) / f"{_safe(sha)}.jsonl"

    def _table(self, model: str, sha: str) -> dict[tuple[str, int], dict]:
        key = (model, sha)
        if key not in self._tables:
            table: dict[tuple[str, int], dict] = {}
            path = self.path(model, sha)
            if path.exists():
                for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                    if not line.strip():
                        continue
                    try:
                        entry = json.loads(line)
                        k = (entry["aid"], int(entry["repeat"]))
                    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                        raise ValueError(f"{path}:{n}: malformed cache line ({exc})") from exc
                    table.setdefault(k, entry)  # first write wins
            self._tables[key] = table
        return self._tables[key]

    def get(self, model: str, sha: str, aid: str, repeat: int) -> dict | None:
        """The cached prediction, or None on a miss."""
        entry = self._table(model, sha).get((aid, repeat))
        return entry["prediction"] if entry else None

    def put(self, model: str, sha: str, aid: str, repeat: int, prediction: dict, *,
            usage: dict | None = None, source: str = "api", ts: str | None = None) -> bool:
        """Append one prediction. A key that is already cached is never
        overwritten: returns False and writes nothing."""
        if repeat < 0:
            raise ValueError(f"repeat must be >= 0, got {repeat}")
        table = self._table(model, sha)
        if (aid, repeat) in table:
            return False
        entry = {"aid": aid, "repeat": repeat, "prediction": _prediction(prediction),
                 "usage": usage, "ts": ts or now_ts(), "source": source}
        path = self.path(model, sha)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, sort_keys=True, ensure_ascii=False) + "\n")
        table[(aid, repeat)] = entry
        return True

    def repeats(self, model: str, sha: str, aid: str) -> list[dict]:
        """Predictions for repeats 0, 1, ... up to the first missing one."""
        out = []
        while (pred := self.get(model, sha, aid, len(out))) is not None:
            out.append(pred)
        return out

    def sources(self, model: str, sha: str) -> set[str]:
        return {e["source"] for e in self._table(model, sha).values()}

    def counts(self) -> dict[tuple[str, str], int]:
        """Entries per (model dir, sha file) on disk."""
        out = {}
        for path in sorted(self.root.glob("*/*.jsonl")):
            out[(path.parent.name, path.stem)] = sum(1 for line in path.open(encoding="utf-8") if line.strip())
        return out

    def import_run_record(self, record: dict) -> int | str:
        """Cache a live eval_llm_classify run's predictions, each at the
        lowest free repeat for its paper. Returns the number written, or
        the reason the record was skipped. Importing a record twice writes
        nothing the second time (its source is already present)."""
        reason = import_skip_reason(record)
        if reason:
            return reason
        model, sha = record["model"], record["prompt_sha"]
        source = f"run-log:{record['ts']}"
        if source in self.sources(model, sha):
            return "already imported"
        written = 0
        for aid, pred in record["predictions"].items():
            repeat = len(self.repeats(model, sha, aid))
            written += self.put(model, sha, aid, repeat, pred, source=source, ts=record["ts"])
        return written


def import_skip_reason(record: dict) -> str | None:
    """Why a run-log record can't seed the cache, or None if it can: only
    schema-2+ live eval_llm_classify runs with a known model and prompt."""
    if record.get("schema", 1) < 2:
        return "schema < 2 (no predictions)"
    # A run made through the cache already put its predictions there;
    # importing it again would duplicate them as a fake extra repeat.
    if "cache" in record or "repeats" in record:
        return "made through the cache"
    if record.get("script") != "eval_llm_classify":
        return f"script {record.get('script')!r}"
    # Records from before --stored existed have no mode; they were all live.
    if record.get("mode", "live") != "live":
        return f"mode {record.get('mode')!r}"
    if not record.get("prompt_sha") or not record.get("model"):
        return "no prompt_sha or model"
    if not record.get("predictions"):
        return "no predictions"
    return None


# --- classifying through the cache ------------------------------------------------

# classify(title, abstract) -> (prediction dict with PREDICTION_KEYS, usage dict
# {"prompt", "cached", "completion"}).
Classify = Callable[[str, str], tuple[dict, dict]]


@dataclass
class CachedRun:
    # aid -> [r0, r1, ...]; a repeat that failed is None
    predictions: dict[str, list[dict | None]] = field(default_factory=dict)
    hits: int = 0
    api_calls: int = 0
    usage: dict = field(default_factory=lambda: {"prompt": 0, "cached": 0, "completion": 0})
    errors: dict[str, str] = field(default_factory=dict)  # aid -> first error


def count_misses(cache: LlmCache, ids, *, model: str, sha: str, repeats: int) -> int:
    return sum(cache.get(model, sha, aid, r) is None for aid in ids for r in range(repeats))


def classify_with_cache(cache: LlmCache, ids, texts: dict[str, tuple[str, str]], *, model: str,
                        sha: str, repeats: int, classify: Classify,
                        on_error: Callable[[str, Exception], None] | None = None) -> CachedRun:
    """Repeats 0..repeats-1 of every paper. A cache hit costs nothing; a
    miss calls `classify` and is cached at once, so an interrupted run
    resumes where it stopped. A failed repeat is None in the paper's list
    and the paper's first error is kept in `errors`."""
    run = CachedRun()
    for aid in ids:
        preds: list[dict | None] = []
        for r in range(repeats):
            pred = cache.get(model, sha, aid, r)
            if pred is not None:
                run.hits += 1
                preds.append(pred)
                continue
            title, abstract = texts[aid]
            try:
                pred, usage = classify(title, abstract)
            except Exception as exc:  # noqa: BLE001 -- one bad paper mustn't stop the run
                run.errors.setdefault(aid, repr(exc))
                if on_error:
                    on_error(aid, exc)
                preds.append(None)
                continue
            run.api_calls += 1
            for k in run.usage:
                run.usage[k] += usage.get(k, 0)
            cache.put(model, sha, aid, r, pred, usage=usage)
            preds.append(_prediction(pred))
        run.predictions[aid] = preds
    return run
