"""Sampling helpers shared by the eval-set builders (stdlib only).

- `hash_sample`: a seeded draw that stays the same as the frame grows. Each
  paper's place in the order depends only on (seed, aid), so a paper added to
  the frame later can only displace papers ranked after it. Used by
  build_eval_set.py, whose sets must be reproducible.
- `uniform_sample` / `stratified_sample`: draws for the interactive human
  labelling builders, where a fresh sample each session is the point.
"""
from __future__ import annotations

import hashlib
import random
from collections.abc import Callable, Hashable, Iterable


def hash_key(seed: int, aid: str) -> str:
    return hashlib.sha256(f"{seed}:{aid}".encode()).hexdigest()


def hash_sample(aids: Iterable[str], n: int, seed: int) -> list[str]:
    """The `n` aids with the smallest sha256(f"{seed}:{aid}"), in that order.
    Deterministic for a given (seed, frame), and independent of the order the
    frame is listed in."""
    return sorted(set(aids), key=lambda aid: hash_key(seed, aid))[:n]


def uniform_sample(rows: list, n: int, rng: random.Random) -> list:
    """`n` rows uniformly at random (all of them if there are fewer)."""
    rows = list(rows)
    rng.shuffle(rows)
    return rows[:n]


def stratified_sample(rows: list[dict], n: int, rng: random.Random,
                      key: Callable[[dict], Hashable] | None = None) -> list[dict]:
    """Split candidates into strata and sample round-robin across them, so
    the sample isn't dominated by whichever stratum happens to be largest.
    The default key is (ai_regex_hit, ai_stage2_keep): borderline/rejected
    papers are exactly the ones that best distinguish filtering methods from
    each other (build_relevance_eval_set.py).
    """
    key = key or (lambda r: (bool(r["ai_regex_hit"]), bool(r["ai_stage2_keep"])))
    strata: dict[Hashable, list[dict]] = {}
    for r in rows:
        strata.setdefault(key(r), []).append(r)
    for group in strata.values():
        rng.shuffle(group)

    out: list[dict] = []
    keys = list(strata.keys())
    i = 0
    while len(out) < n and any(strata.values()):
        k = keys[i % len(keys)]
        if strata[k]:
            out.append(strata[k].pop())
        i += 1
    return out
