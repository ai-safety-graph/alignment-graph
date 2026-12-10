"""
Label store for the offline evals: eval sets (which papers to score) and
annotations (who or what judged each paper), both committed under `evals/`.
See evals/README.md for the file formats and the gold policy.

Stdlib only, like _eval_common.py, so it can be imported and unit-tested
without the pipeline's heavy dependencies.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from _sampling import hash_key

REPO_ROOT = Path(__file__).resolve().parent.parent
EVALS_DIR = REPO_ROOT / "evals"
ANNOTATIONS_PATH = EVALS_DIR / "labels" / "annotations.jsonl"
SETS_DIR = EVALS_DIR / "sets"
RUBRIC_PATH = EVALS_DIR / "rubric.md"

TASKS = ("relevant", "tags")
LABELLER_KINDS = ("llm", "human")
POLICIES = ("prefer-human", "human-only", "llm-only")
DEFAULT_POLICY = "prefer-human"

# Gold sources, in the order eval headers print them.
SOURCES = ("human", "llm-consensus", "llm-single", "legacy")
CONTESTED = "contested"

# Labeller id of the labels migrated from data/*_eval_set.json: made by
# Claude, but nothing recorded which model, prompt or rubric.
LEGACY_LABELLER_ID = "claude-unrecorded"

_SET_KEYS = ("name", "description", "sampling_frame", "created", "aids", "strata", "titles")


class LabelStoreError(ValueError):
    pass


def rubric_sha(path: Path = RUBRIC_PATH) -> str:
    """Version of the labelling rubric: the first 12 hex characters of a
    sha256 over the file's bytes. Recorded as `labeller.rubric_sha` on
    every judge annotation, so any edit to the rubric starts a new label
    version."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:12]


# --- annotations ---------------------------------------------------------------


def now_ts() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def make_annotation(
    aid: str,
    task: str,
    value,
    *,
    kind: str,
    labeller_id: str,
    run_id: str,
    prompt_sha: str | None = None,
    rubric_sha: str | None = None,
    rationale: str = "",
    borderline: bool = False,
    ts: str | None = None,
    legacy: bool = False,
) -> dict:
    """One judgment, in the annotations.jsonl line format. Validated."""
    record = {
        "aid": aid,
        "task": task,
        "value": value,
        "labeller": {"kind": kind, "id": labeller_id, "prompt_sha": prompt_sha,
                     "rubric_sha": rubric_sha, "run_id": run_id},
        "rationale": rationale,
        "borderline": borderline,
        "ts": ts or now_ts(),
    }
    if legacy:
        record["legacy"] = True
    validate_annotation(record)
    return record


def parse_ts(ts: str) -> datetime:
    """An annotation's `ts` as an aware datetime. Compared as datetimes, not
    text: `...:00.5Z` sorts before `...:00Z` as a string."""
    parsed = datetime.fromisoformat(ts)
    if parsed.tzinfo is None:
        raise ValueError(f"timestamp {ts!r} has no timezone")
    return parsed


def validate_annotation(a: dict) -> None:
    def fail(msg: str) -> None:
        raise LabelStoreError(f"{msg}: {json.dumps(a, ensure_ascii=False)[:200]}")

    if not isinstance(a, dict):
        fail("an annotation must be a JSON object")

    if not isinstance(a.get("aid"), str) or not a["aid"].startswith("https://arxiv.org/abs/"):
        fail("aid must be a canonical arXiv abs URL")
    if a.get("task") not in TASKS:
        fail(f"task must be one of {TASKS}")
    value = a.get("value")
    if a["task"] == "relevant" and not isinstance(value, bool):
        fail("a 'relevant' value must be true or false")
    if a["task"] == "tags" and not (
        isinstance(value, dict) and all(isinstance(k, str) and isinstance(v, bool) for k, v in value.items())
    ):
        fail("a 'tags' value must map tag phrases to true/false")
    labeller = a.get("labeller")
    if not isinstance(labeller, dict) or labeller.get("kind") not in LABELLER_KINDS:
        fail(f"labeller.kind must be one of {LABELLER_KINDS}")
    for key in ("id", "run_id"):
        if not isinstance(labeller.get(key), str) or not labeller[key]:
            fail(f"labeller.{key} must be a non-empty string")
    for key in ("prompt_sha", "rubric_sha"):
        if labeller.get(key) is not None and not isinstance(labeller[key], str):
            fail(f"labeller.{key} must be a string or null")
    if not isinstance(a.get("borderline"), bool):
        fail("borderline must be true or false")
    try:
        parse_ts(a.get("ts"))
    except (TypeError, ValueError):
        fail("ts must be an ISO 8601 timestamp with a timezone")
    # is_legacy tests `is True`, so anything else would silently rank as a
    # recorded judge.
    if "legacy" in a and a["legacy"] is not True:
        fail("legacy, when present, must be true")


def load_annotations(path: Path = ANNOTATIONS_PATH) -> list[dict]:
    """Every annotation in the store, in file order. A missing file is an
    empty store; a malformed line is an error naming its line number."""
    path = Path(path)
    if not path.exists():
        return []
    out = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
            validate_annotation(record)
        except (json.JSONDecodeError, LabelStoreError) as exc:
            raise LabelStoreError(f"{path}:{lineno}: {exc}") from exc
        out.append(record)
    return out


def append_annotations(records: list[dict], path: Path = ANNOTATIONS_PATH) -> int:
    """Append records to the store (never rewrites it). Returns the count."""
    for r in records:
        validate_annotation(r)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return len(records)


def index_annotations(annotations: list[dict]) -> dict[tuple[str, str], list[dict]]:
    """Group annotations by (aid, task), keeping file order within a group."""
    index: dict[tuple[str, str], list[dict]] = {}
    for a in annotations:
        index.setdefault((a["aid"], a["task"]), []).append(a)
    return index


def is_legacy(a: dict) -> bool:
    return a.get("legacy") is True


# --- gold resolution -----------------------------------------------------------


@dataclass(frozen=True)
class Gold:
    """The resolved label for one (paper, task).

    `value` is None when `source` is "contested". For tags, `value` holds
    only the phrases the labellers agreed on; `contested_tags` lists the
    rest, which are left out of scoring rather than voiding the paper.
    """

    value: object
    source: str
    n_annotations: int
    contested_tags: tuple[str, ...] = ()
    # (labeller id, rubric_sha) of the annotations the gold came from, so an
    # eval can say whose judgment it measured agreement with.
    labellers: tuple[tuple[str, str | None], ...] = ()

    @property
    def contested(self) -> bool:
        return self.source == CONTESTED


def _latest_per_human(humans: list[dict]) -> list[dict]:
    """A human who labels a paper twice has changed their mind: keep their
    latest judgment. (LLM samples are kept, since disagreement between
    samples of one judge is the signal for `contested`.)"""
    latest: dict[str, dict] = {}
    for a in sorted(humans, key=lambda a: parse_ts(a["ts"])):
        latest[a["labeller"]["id"]] = a
    return list(latest.values())


def _combine(values: list, rule: str) -> tuple[bool, object]:
    """(agreed, value). `majority`: the strictly most common value wins, a
    tie is a disagreement. `unanimous`: any disagreement is one."""
    counts = Counter(values).most_common()
    if len(counts) == 1:
        return True, counts[0][0]
    if rule == "majority" and counts[0][1] > counts[1][1]:
        return True, counts[0][0]
    return False, None


def _labellers(pool: list[dict]) -> tuple[tuple[str, str | None], ...]:
    return tuple(sorted({(a["labeller"]["id"], a["labeller"].get("rubric_sha")) for a in pool},
                        key=lambda x: (x[0], x[1] or "")))


def _resolve_pool(pool: list[dict], task: str, source: str, rule: str) -> Gold:
    who = _labellers(pool)
    if task == "relevant":
        agreed, value = _combine([a["value"] for a in pool], rule)
        if not agreed:
            return Gold(None, CONTESTED, len(pool), labellers=who)
        return Gold(value, source, len(pool), labellers=who)

    phrases = sorted({p for a in pool for p in a["value"]})
    resolved: dict[str, bool] = {}
    contested: list[str] = []
    for phrase in phrases:
        agreed, value = _combine([a["value"][phrase] for a in pool if phrase in a["value"]], rule)
        if agreed:
            resolved[phrase] = value
        else:
            contested.append(phrase)
    return Gold(resolved, source, len(pool), tuple(contested), labellers=who)


def judge_version(a: dict) -> tuple[str, str | None, str | None]:
    """The version of the LLM judge behind an annotation: (model id,
    prompt_sha, rubric_sha)."""
    lab = a["labeller"]
    return lab["id"], lab.get("prompt_sha"), lab.get("rubric_sha")


def _latest_version(recorded: list[dict]) -> list[dict]:
    """Only the annotations of the newest judge version among `recorded`:
    the version with the latest annotation `ts` (a judge run stamps its
    annotations with the run's start time), with a tie going to the version
    appended later in the store. A new rubric, prompt or model supersedes
    the old judgments of the same paper, the way a human's latest judgment
    replaces their earlier one; the old lines stay in the store as history
    but no longer vote. With a second judge model, whichever ran last wins;
    pass rubric_sha to pin an older rubric."""
    if not recorded:
        return recorded
    newest: dict[tuple, tuple] = {}
    for i, a in enumerate(recorded):
        v, key = judge_version(a), (parse_ts(a["ts"]), i)
        if v not in newest or key > newest[v]:
            newest[v] = key
    latest = max(newest, key=lambda v: newest[v])
    return [a for a in recorded if judge_version(a) == latest]


def _llm_gold(llms: list[dict], task: str) -> Gold | None:
    # Recorded judges outrank the legacy labels (no model, prompt or rubric
    # on record); legacy labels count only when nothing better exists, so a
    # recorded judge disagreeing with a legacy label doesn't make the paper
    # contested. Among recorded judges only the newest version votes.
    recorded = _latest_version([a for a in llms if not is_legacy(a)])
    pool = recorded or llms
    if not pool:
        return None
    if not recorded:
        source = "legacy"
    else:
        source = "llm-single" if len(pool) == 1 else "llm-consensus"
    return _resolve_pool(pool, task, source, "unanimous")


# Labeller tier of each gold source: tags are resolved from the same tier as
# the paper's relevance gold (see resolve_tag_set).
_TIER_OF_SOURCE = {"human": "human", "llm-consensus": "llm", "llm-single": "llm", "legacy": "legacy"}
TIERS = ("human", "llm", "legacy")
# Kinds of gold that eval metrics are reported on separately (ResolvedSet.tier_aids).
GOLD_KINDS = ("human", "llm")


def resolve_gold(
    annotations: list[dict] | dict[tuple[str, str], list[dict]],
    aid: str,
    task: str,
    policy: str = DEFAULT_POLICY,
    *,
    rubric_sha: str | None = None,
    tier: str | None = None,
) -> Gold | None:
    """Resolve the gold label for (aid, task) under `policy`, or None if
    the policy leaves no annotation to resolve from.

    Policies: `prefer-human` uses the human majority if any human labelled
    the paper, else the LLM consensus; `human-only` and `llm-only` use just
    that kind. LLM annotations must agree unanimously, humans by strict
    majority; otherwise the result is contested. `rubric_sha`, if given,
    keeps only LLM annotations made under that rubric (legacy labels have
    none, so it excludes them). `tier`, if given, resolves only from that
    kind of labeller: `human`, `llm` (recorded judges) or `legacy`.
    `annotations` is the list from load_annotations or its
    index_annotations grouping.
    """
    if policy not in POLICIES:
        raise LabelStoreError(f"unknown gold policy {policy!r}; expected one of {POLICIES}")
    if task not in TASKS:
        raise LabelStoreError(f"unknown task {task!r}; expected one of {TASKS}")
    if tier is not None and tier not in TIERS:
        raise LabelStoreError(f"unknown tier {tier!r}; expected one of {TIERS}")
    index = annotations if isinstance(annotations, dict) else index_annotations(annotations)
    group = index.get((aid, task), [])

    humans = _latest_per_human([a for a in group if a["labeller"]["kind"] == "human"])
    llms = [a for a in group if a["labeller"]["kind"] == "llm"]
    if rubric_sha is not None:
        llms = [a for a in llms if a["labeller"].get("rubric_sha") == rubric_sha]

    if tier == "human":
        humans = humans if policy != "llm-only" else []
        if task == "tags":
            # A human's tags count only while their own latest relevance
            # call is still "relevant": tags given before they changed their
            # mind to "not relevant" are stale.
            rel_humans = _latest_per_human([a for a in index.get((aid, "relevant"), [])
                                            if a["labeller"]["kind"] == "human"])
            still_relevant = {a["labeller"]["id"] for a in rel_humans if a["value"] is True}
            humans = [a for a in humans if a["labeller"]["id"] in still_relevant]
        return _resolve_pool(humans, task, "human", "majority") if humans else None
    if tier is not None:
        if policy == "human-only":
            return None
        return _llm_gold([a for a in llms if is_legacy(a) == (tier == "legacy")], task)

    if policy != "llm-only" and humans:
        return _resolve_pool(humans, task, "human", "majority")
    if policy == "human-only":
        return None
    return _llm_gold(llms, task)


@dataclass
class ResolvedSet:
    """Gold labels for one task over an eval set, plus what was left out."""

    task: str
    policy: str
    gold: dict[str, Gold]  # aid -> scorable gold (contested excluded)
    contested: list[str]
    unlabeled: list[str]
    # Tags only: papers whose relevance gold is false, so there are no tags
    # to score (resolve_tag_set).
    not_relevant: list[str] = field(default_factory=list)

    def restrict(self, aids) -> ResolvedSet:
        """The gold of just these papers, e.g. the ones a run actually
        scored, so a run log's label counts and gold_sha describe what was
        scored. Contested/unlabeled/not-relevant lists are restricted too."""
        keep = set(aids)
        return ResolvedSet(
            self.task, self.policy,
            {aid: g for aid, g in self.gold.items() if aid in keep},
            [aid for aid in self.contested if aid in keep],
            [aid for aid in self.unlabeled if aid in keep],
            [aid for aid in self.not_relevant if aid in keep],
        )

    def source_counts(self) -> dict[str, int]:
        counts = {s: 0 for s in SOURCES}
        for g in self.gold.values():
            counts[g.source] += 1
        counts[CONTESTED] = len(self.contested)
        counts["unlabeled"] = len(self.unlabeled)
        if self.task == "tags":
            counts["not-relevant"] = len(self.not_relevant)
        return counts

    def judges(self) -> list[tuple[str, str | None]]:
        """The LLM labellers (id, rubric_sha) behind the scorable gold,
        legacy included. Empty when every gold label is human."""
        out = {who for g in self.gold.values() if g.source != "human" for who in g.labellers}
        return sorted(out, key=lambda x: (x[0], x[1] or ""))

    def judge_note(self) -> str | None:
        """How to read metrics against this gold, e.g. `agreement with judge
        claude-opus-5-5 under rubric be961369b4bb, not accuracy`. None when
        every gold label is human."""
        judges = self.judges()
        if not judges:
            return None
        names = ", ".join(f"{jid} under rubric {rs}" if rs else f"{jid} (no rubric recorded)" for jid, rs in judges)
        n_human = len(self.tier_aids()["human"])
        human = (f" on LLM gold; the {n_human} paper(s) with human gold are scored separately" if n_human else "")
        return f"agreement with judge {names}, not accuracy{human}"

    def tier_aids(self) -> dict[str, list[str]]:
        """The scorable papers by kind of gold: `human`, or `llm` (recorded
        judges and legacy labels). Metrics on the two never pool: human
        gold measures accuracy against people, LLM gold agreement with a
        judge."""
        out: dict[str, list[str]] = {t: [] for t in GOLD_KINDS}
        for aid, g in self.gold.items():
            out["human" if g.source == "human" else "llm"].append(aid)
        return out

    @property
    def mixed(self) -> bool:
        """True when the gold has both human and LLM labels, so metrics must
        be reported per kind of gold."""
        return all(self.tier_aids().values())

    def contested_tag_count(self) -> int:
        return sum(len(g.contested_tags) for g in self.gold.values())

    def header(self) -> str:
        """e.g. `gold (relevant, prefer-human): 50 legacy, 0 human, 0 contested`."""
        counts = self.source_counts()
        parts = [f"{n} {name}" for name, n in counts.items() if n or name in ("human", CONTESTED)]
        if self.task == "tags" and self.contested_tag_count():
            parts.append(f"{self.contested_tag_count()} contested tag phrase(s) left out")
        return f"gold ({self.task}, {self.policy}): " + ", ".join(parts)

    def fingerprint(self) -> str:
        """sha256 over the resolved gold, so a run log shows whether two runs
        were scored against the same labels even as the store grows."""
        payload = sorted((aid, g.source, g.value) for aid, g in self.gold.items())
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def resolve_set(
    aids: list[str],
    annotations: list[dict] | dict[tuple[str, str], list[dict]],
    task: str,
    policy: str = DEFAULT_POLICY,
    *,
    rubric_sha: str | None = None,
) -> ResolvedSet:
    index = annotations if isinstance(annotations, dict) else index_annotations(annotations)
    gold: dict[str, Gold] = {}
    contested: list[str] = []
    unlabeled: list[str] = []
    for aid in aids:
        g = resolve_gold(index, aid, task, policy, rubric_sha=rubric_sha)
        if g is None:
            unlabeled.append(aid)
        elif g.contested:
            contested.append(aid)
        else:
            gold[aid] = g
    return ResolvedSet(task, policy, gold, contested, unlabeled)


def resolve_tag_set(
    rel: ResolvedSet,
    annotations: list[dict] | dict[tuple[str, str], list[dict]],
    *,
    rubric_sha: str | None = None,
) -> ResolvedSet:
    """Tag gold for the papers of a relevance ResolvedSet, consistent with
    their relevance gold:

    - a paper whose relevance gold is false has no tags to score
      (`not_relevant`), whatever older tag labels say;
    - otherwise its tags come from the same tier of labeller as its
      relevance gold, so a human's relevance call is never paired with an
      LLM's or a legacy label's tags.

    Papers without scorable relevance gold are left out entirely.
    """
    if rel.task != "relevant":
        raise LabelStoreError("resolve_tag_set needs a 'relevant' ResolvedSet")
    index = annotations if isinstance(annotations, dict) else index_annotations(annotations)
    out = ResolvedSet("tags", rel.policy, {}, [], [], [])
    for aid, rg in rel.gold.items():
        if rg.value is False:
            out.not_relevant.append(aid)
            continue
        g = resolve_gold(index, aid, "tags", rel.policy, rubric_sha=rubric_sha, tier=_TIER_OF_SOURCE[rg.source])
        if g is None:
            out.unlabeled.append(aid)
        elif g.contested:
            out.contested.append(aid)
        else:
            out.gold[aid] = g
    return out


def gold_fields(resolved: list[ResolvedSet], rubric_sha: str | None = None) -> dict:
    """The run-log keys describing what a run was scored against."""
    policies = {rs.policy for rs in resolved}
    if len(policies) != 1:
        raise LabelStoreError(f"resolved sets use different policies: {sorted(policies)}")
    return {
        "gold_policy": policies.pop(),
        "gold_rubric_sha": rubric_sha,
        "label_sources": {rs.task: rs.source_counts() for rs in resolved},
        "gold_sha": {rs.task: rs.fingerprint() for rs in resolved},
        "gold_judges": {rs.task: [list(j) for j in rs.judges()] for rs in resolved},
    }


# --- eval sets -----------------------------------------------------------------


def set_path(name_or_path: str) -> Path:
    """A set name (`llm-v1`) maps to evals/sets/<name>.json; anything that
    looks like a path is taken as one."""
    if name_or_path.endswith(".json") or "/" in name_or_path:
        return Path(name_or_path)
    return SETS_DIR / f"{name_or_path}.json"


def make_set(
    name: str,
    *,
    description: str,
    sampling_frame: str,
    aids: list[str],
    strata: dict[str, str] | None = None,
    titles: dict[str, str] | None = None,
    created: str | None = None,
) -> dict:
    s = {
        "name": name,
        "description": description,
        "sampling_frame": sampling_frame,
        "created": created or now_ts(),
        "aids": list(aids),
        "strata": dict(strata or {}),
        "titles": dict(titles or {}),
    }
    validate_set(s)
    return s


def validate_set(s: dict) -> None:
    missing = [k for k in _SET_KEYS if k not in s]
    if missing:
        raise LabelStoreError(f"eval set is missing keys {missing}")
    aids = s["aids"]
    if not isinstance(aids, list) or not all(isinstance(a, str) for a in aids):
        raise LabelStoreError("eval set 'aids' must be a list of strings")
    if len(set(aids)) != len(aids):
        raise LabelStoreError(f"eval set {s['name']!r} lists an aid more than once")
    for key in ("strata", "titles"):
        stray = set(s[key]) - set(aids)
        if stray:
            raise LabelStoreError(f"eval set {s['name']!r} has {key} for aids not in the set: {sorted(stray)[:3]}")


def load_set(name_or_path: str) -> dict:
    path = set_path(name_or_path)
    if not path.exists():
        raise LabelStoreError(f"eval set {path} not found")
    s = json.loads(path.read_text(encoding="utf-8"))
    validate_set(s)
    return s


def save_set(s: dict, path: Path | None = None) -> Path:
    validate_set(s)
    path = Path(path) if path else set_path(s["name"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(s, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def add_to_set(name_or_path: str, aid: str, title: str, *, description: str, sampling_frame: str,
               stratum: str | None = None) -> Path:
    """Add one paper to a set (created with the given description and
    sampling frame if it doesn't exist yet). A paper already in it is left
    alone. Used by the human-labelling builders."""
    path = set_path(name_or_path)
    if path.exists():
        s = load_set(name_or_path)
    else:
        s = make_set(path.stem, description=description, sampling_frame=sampling_frame, aids=[])
    if aid not in s["aids"]:
        s["aids"].append(aid)
        s["titles"][aid] = title
        if stratum is not None:
            s["strata"][aid] = stratum
    return save_set(s, path)


def human_labelled(annotations: list[dict], labeller_id: str, task: str) -> set[str]:
    """Aids this human has already labelled for `task`."""
    return {a["aid"] for a in annotations
            if a["task"] == task and a["labeller"]["kind"] == "human" and a["labeller"]["id"] == labeller_id}


def human_done_for_llm_set(annotations: list[dict], labeller_id: str) -> set[str]:
    """Aids this human has fully labelled for the LLM classifier: their
    latest relevance call is "not relevant" (no tags to give), or they have
    given tags. A paper they only judged for relevance (in
    build_relevance_eval_set.py, or by skipping every tag phrase) is not
    done: it still needs tags, so it is offered again. Answering its
    relevance again just appends a newer judgment, and the latest wins."""
    mine = [a for a in annotations if a["labeller"]["kind"] == "human" and a["labeller"]["id"] == labeller_id]
    latest_rel: dict[str, dict] = {}
    for a in sorted((a for a in mine if a["task"] == "relevant"), key=lambda a: parse_ts(a["ts"])):
        latest_rel[a["aid"]] = a
    tagged = {a["aid"] for a in mine if a["task"] == "tags"}
    return tagged | {aid for aid, a in latest_rel.items() if a["value"] is False}


# --- human review ----------------------------------------------------------------

# Review-queue buckets, in the order review_labels.py offers them.
REVIEW_BUCKETS = ("contested", "classifier-split", "judge-borderline", "random")
# The set holding Session D's classifier-split papers (make_review_split_set.py).
SPLIT_SET = "review-split-v1"
# Sets never offered for human review by default: the canary's answers are
# its strata, not labels.
NOT_REVIEWED_BY_DEFAULT = ("canary",)


def rubric_sections(path: Path = RUBRIC_PATH) -> dict[str, str]:
    """The rubric split at its `##` and `###` headings: heading text (without
    the hashes) -> the text up to the next heading of either level, stripped.
    So "1. Relevance" holds only the core definition, before "1.1"."""
    sections: dict[str, str] = {}
    heading: str | None = None
    body: list[str] = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.startswith(("## ", "### ")):
            if heading is not None:
                sections[heading] = "\n".join(body).strip()
            heading, body = line.lstrip("#").strip(), []
        elif heading is not None:
            body.append(line)
    if heading is not None:
        sections[heading] = "\n".join(body).strip()
    return sections


def latest_human_annotations(group: list[dict]) -> list[dict]:
    """Each human's latest annotation in one (paper, task) group: the
    judgments that vote on its human gold."""
    return _latest_per_human([a for a in group if a["labeller"]["kind"] == "human"])


def latest_judge_annotations(group: list[dict]) -> list[dict]:
    """The recorded-judge annotations of one (paper, task) group that vote
    on its gold: the newest judge version's (legacy and humans left out)."""
    return _latest_version([a for a in group if a["labeller"]["kind"] == "llm" and not is_legacy(a)])


def review_queue(
    aids: list[str],
    annotations: list[dict] | dict[tuple[str, str], list[dict]],
    labeller_id: str,
    *,
    split_aids: set[str] | frozenset[str] = frozenset(),
    seed: int = 0,
) -> list[tuple[str, str]]:
    """The papers `labeller_id` has not yet judged for relevance, as (aid,
    bucket) in review order:

    1. `contested`: the judge's samples disagree (llm-only gold contested),
       or the humans so far are tied;
    2. `classifier-split`: in `split_aids` (repeated classifier runs
       disagreed);
    3. `judge-borderline`: a sample of the newest judge version flagged it;
    4. `random`: everything else.

    A paper is in its first matching bucket only. Contested and split papers
    are ordered by aid; borderline and random papers by the seeded hash
    order of _sampling.hash_sample, so the order is stable as the store
    grows."""
    index = annotations if isinstance(annotations, dict) else index_annotations(annotations)
    done = {aid for (aid, task), group in index.items() if task == "relevant"
            and any(a["labeller"]["kind"] == "human" and a["labeller"]["id"] == labeller_id for a in group)}
    buckets: dict[str, list[str]] = {b: [] for b in REVIEW_BUCKETS}
    for aid in dict.fromkeys(aids):
        if aid in done:
            continue
        llm = resolve_gold(index, aid, "relevant", "llm-only")
        mixed = resolve_gold(index, aid, "relevant", "prefer-human")
        if (llm is not None and llm.contested) or (mixed is not None and mixed.contested):
            buckets["contested"].append(aid)
        elif aid in split_aids:
            buckets["classifier-split"].append(aid)
        elif any(a["borderline"] for a in latest_judge_annotations(index.get((aid, "relevant"), []))):
            buckets["judge-borderline"].append(aid)
        else:
            buckets["random"].append(aid)
    buckets["contested"].sort()
    buckets["classifier-split"].sort()
    for b in ("judge-borderline", "random"):
        buckets[b].sort(key=lambda aid: hash_key(seed, aid))
    return [(aid, b) for b in REVIEW_BUCKETS for aid in buckets[b]]
