#!/usr/bin/env python3
"""
Build the canary eval set (evals/sets/canary.json): a handful of real,
unambiguous papers the judge must get 100% right. Run once and kept for
the record, like migrate_eval_sets.py.

The canary has no labels in the annotation store. Each paper's expected
answer is its stratum: `clear-safety` (expected relevant) or
`clear-unrelated` (expected not relevant). judge_report.py checks the
judge's verdicts against the strata.

How the papers were chosen:
1. Candidates come from read-only heuristic queries:
   - clear-safety: production says relevant with confidence >= 0.95, and
     the title has a strong safety term (SAFETY_TITLE_RE);
   - clear-unrelated: production says not relevant with confidence >=
     0.95, and the title has none of a broad list of safety-adjacent terms
     (ADJACENT_TITLE_RE).
   Candidates are listed in a fixed pseudo-random order (md5 of the aid).
2. From those lists, papers were picked by title alone, before any judge
   run, skipping anything that could be read as a grey zone (for example
   text-to-image attacks, field-level papers, security uses of LLMs). The
   picks are the PICKS constant below.

Usage:
    python scripts/make_canary_set.py --candidates   # list candidates, write nothing
    python scripts/make_canary_set.py                # write evals/sets/canary.json from PICKS
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent.parent / ".env", override=False)
except ImportError:
    pass

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from _labels import LabelStoreError, make_set, save_set, set_path  # noqa: E402

from aisafety_pipeline.db import connect  # noqa: E402

NAME = "canary"
SAFETY_TITLE_RE = (r"(jailbreak|reward hacking|mechanistic interpretab|sparse autoencoder|deceptive alignment|"
                   r"scheming|red[- ]teaming|corrigib|AI safety|alignment faking|sycophan|backdoor)")
ADJACENT_TITLE_RE = (r"(safe|safety|align|robust|attack|advers|fair|privacy|bias|trust|risk|harm|ethic|secur|"
                     r"toxic|jailbreak|explain|interpret|govern|polic|human|uncertain|hallucin|poison|watermark|"
                     r"deepfake|agent|law|regulat|audit|bench|evaluat|abstain|fail|reliab|verif)")

_CANDIDATES = """
SELECT id, title FROM papers
WHERE llm_relevant = %s AND llm_confidence >= 0.95 AND title {op} %s
ORDER BY md5(id) LIMIT %s
"""

PICKS = {
    "clear-safety": [
        "https://arxiv.org/abs/2405.21018",  # Improved Techniques for Optimization-Based Jailbreaking on LLMs
        "https://arxiv.org/abs/2603.29038",  # Trojan-Speak: Bypassing Constitutional Classifiers ...
        "https://arxiv.org/abs/2602.18514",  # Red-Teaming Case Study on Indirect Prompt Injection ...
        "https://arxiv.org/abs/2604.26130",  # reward-lens: A Mechanistic Interpretability Library for Reward Models
        "https://arxiv.org/abs/2604.24668",  # Measuring LLM Sycophancy in Agentic Financial Applications
        "https://arxiv.org/abs/1909.02742",  # Invisible Backdoor Attacks on Deep Neural Networks ...
        "https://arxiv.org/abs/2206.10341",  # Neurotoxin: Durable Backdoors in Federated Learning
    ],
    "clear-unrelated": [
        "https://arxiv.org/abs/2512.02240",  # Lightweight Latent Reasoning for Narrative Tasks
        "https://arxiv.org/abs/1909.11503",  # Improve Language Modelling for Code Completion ...
        "https://arxiv.org/abs/2505.10861",  # Improving the Data-efficiency of RL by Warm-starting with LLM
        "https://arxiv.org/abs/2611.17600",  # LightTAR: ... Multimodal Tabular Learning
        "https://arxiv.org/abs/2605.17431",  # MATE: Solving Contextual Markov Decision Processes ...
        "https://arxiv.org/abs/2611.02788",  # Rethinking Neural Decompilation ...
        "https://arxiv.org/abs/2612.00919",  # Residual Ordered Action Tokenization
    ],
}

DESCRIPTION = (
    "Canary set: papers that are unambiguously AI-safety relevant (stratum clear-safety) or unambiguously "
    "unrelated (stratum clear-unrelated). The judge must agree with every stratum; a miss means the judge "
    "or the rubric is broken. Expected answers are the strata, not annotations."
)
SAMPLING_FRAME = (
    "Real papers from `papers`. Candidates: production llm_relevant with llm_confidence >= 0.95 and a strong "
    "safety term in the title (clear-safety), or production not relevant with llm_confidence >= 0.95 and no "
    "safety-adjacent term in the title (clear-unrelated); regexes in scripts/make_canary_set.py. Picked by "
    "title from those candidates before any judge run, skipping possible grey zones."
)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=None, help="PostgreSQL DSN; defaults to $DATABASE_URL")
    ap.add_argument("--candidates", action="store_true", help="List candidates and stop")
    ap.add_argument("--n", type=int, default=25, help="Candidates per stratum to list")
    args = ap.parse_args()

    conn = connect(args.db)
    try:
        if args.candidates:
            for stratum, relevant, op, regex in (("clear-safety", True, "~*", SAFETY_TITLE_RE),
                                                 ("clear-unrelated", False, "!~*", ADJACENT_TITLE_RE)):
                print(f"== {stratum}")
                for r in conn.execute(_CANDIDATES.format(op=op), (relevant, regex, args.n)).fetchall():
                    print(f"  {r['id']}  {r['title']}")
            return 0
        aids = [aid for picks in PICKS.values() for aid in picks]
        rows = conn.execute("SELECT id, title FROM papers WHERE id = ANY(%s)", (aids,)).fetchall()
    finally:
        conn.close()

    titles = {r["id"]: " ".join(r["title"].split()) for r in rows}
    missing = [aid for aid in aids if aid not in titles]
    if missing:
        raise LabelStoreError(f"picked papers not in `papers`: {missing}")
    path = set_path(NAME)
    if path.exists():
        print(f"{path} already exists; this script runs once. Delete it first to rebuild.")
        return 1
    s = make_set(NAME, description=DESCRIPTION, sampling_frame=SAMPLING_FRAME, aids=aids,
                 strata={aid: stratum for stratum, picks in PICKS.items() for aid in picks},
                 titles={aid: titles[aid] for aid in aids})
    print(f"wrote {save_set(s)} ({len(aids)} papers)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
