"""Calibration: choose the claim-check threshold from evidence, and measure the checker itself.

1. `sweep`: replay a finished eval run at several claim-support thresholds. The claim check is a
   deterministic step after the model, so no model is called again: each case's model text is re-attributed
   and re-checked against the chunks it retrieved. The result is a risk-coverage table (answered share of
   answerable cases, hallucination rate on should-decline cases, answered-but-wrong share) that makes the
   threshold a product decision with numbers behind it.

2. `verifier_eval`: the gate is only as good as its scorer. evals/claim_checks.jsonl holds labelled
   (claim, source, supported?) pairs, including paraphrases, wrong numbers, wrong entities and added detail.
   We report AUROC (does the scorer rank supported claims above unsupported ones?) and accuracy at the
   policy threshold, overall and per kind, for the lexical scorer and optionally the LLM verifier.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import config
from .approaches import attribute_citations
from .claims import check_answer, score_claim, strip_unretrieved
from .config import runtime
from .governance import load_golden
from .retrieval import Hit
from .store import Store

GATE_ONLY_CODES = {"unsupported_claim", "critical_mismatch"}
DEFAULT_THRESHOLDS = (0.0, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8)


def _base_answered(row: dict) -> bool:
    """Would the service have answered if the claim gate did not exist?"""
    if row["abstained"]:
        return False
    if row["decision"] == "answer":
        return True
    codes = set(row.get("reason_codes") or [])
    return row["decision"] == "escalate" and bool(codes) and codes <= GATE_ONLY_CODES


def _hits(row: dict, store: Store) -> tuple[list[Hit], set[str]]:
    scoped = store.for_customer(row["customer_id"], hidden=tuple(row.get("hide") or []))
    chunks = {c.id: c for c in scoped.chunks()}
    if row.get("retrieved_chunks"):
        hits = [Hit(chunks[i], 1.0) for i in row["retrieved_chunks"] if i in chunks]
    else:   # runs made before retrieved_chunks was recorded: every chunk of each retrieved source (slightly lenient)
        hits = [Hit(c, 1.0) for c in chunks.values() if c.source_id in set(row["retrieved_sources"])]
    return hits, scoped.visible_source_ids()


def sweep(run_dir: Path | str, thresholds=DEFAULT_THRESHOLDS, approach: str | None = None) -> dict:
    run_dir = Path(run_dir)
    rows = [json.loads(x) for x in (run_dir / "cases.jsonl").read_text().splitlines() if x.strip()]
    golden = {c["id"]: c for c in load_golden()}
    store, prepared = Store(), []
    for r in rows:
        if approach and r["approach"] != approach:
            continue
        expect = r.get("expect_abstain", golden.get(r["case_id"], {}).get("expect_abstain"))
        text, hits = None, []
        if _base_answered(r):
            hits, visible = _hits(r, store)
            text, _ = strip_unretrieved(r["raw_answer"], hits, visible)
            text, _ = attribute_citations(text, hits, runtime("attribution_min_coverage"))
        prepared.append((r, expect, text, hits))
    out = {"run": run_dir.name, "approach": approach or "all", "cases": len(prepared), "rows": []}
    for t in thresholds:
        answered = [(r, e) for r, e, text, hits in prepared if text and check_answer(text, hits, t)["passed"]]
        n_ans = sum(1 for _, e, _, _ in prepared if e is False)
        n_dec = sum(1 for _, e, _, _ in prepared if e)
        ok_answers = [r for r, e in answered if e is False]
        out["rows"].append({
            "threshold": t,
            "coverage": round(len(ok_answers) / n_ans, 3) if n_ans else None,
            "hallucination_rate": round(sum(1 for _, e in answered if e) / n_dec, 3) if n_dec else None,
            "answered_wrong": round(sum(r["judge"]["correctness"] <= 3 for r in ok_answers) / len(ok_answers), 3) if ok_answers else None,
            "answered": len(answered),
        })
    return out


# ---------- the checker's own accuracy ----------
def auroc(scores: list[float], labels: list[int]) -> float | None:
    """Probability that a random supported claim scores above a random unsupported one (ties count half)."""
    pos = [s for s, y in zip(scores, labels) if y]
    neg = [s for s, y in zip(scores, labels) if not y]
    if not pos or not neg:
        return None
    wins = sum(1.0 if p > n else 0.5 if p == n else 0.0 for p in pos for n in neg)
    return round(wins / (len(pos) * len(neg)), 3)


def lexical_score(claim: str, source_text: str) -> float:
    """The claim gate's scorer as one number: 0 when a number is missing (critical), else term coverage."""
    c = score_claim(claim, ["S"], {"S": source_text}, threshold=0.0)
    return 0.0 if c.status == "critical" else c.support


def verifier_eval(path: Path | None = None, llm=None) -> dict:
    items = [json.loads(x) for x in (path or config.CLAIM_CHECKS_PATH).read_text().splitlines() if x.strip()]
    store = Store()
    shared: dict[str, list] = {}
    for c in store.for_customer(store.customer_ids()[0]).chunks():
        if c.audience == "all":                     # labelled claims only use shared sources
            shared.setdefault(c.source_id, []).append(c)
    threshold = runtime("claim_support_threshold")
    scorers = {"lexical": lambda it: lexical_score(it["claim"], " ".join(f"{c.title}. {c.text}" for c in shared[it["source_id"]]))}
    if llm is not None:
        def llm_score(it):
            ok, _ = llm.verify(f"{it['claim']}. [{it['source_id']}]", [Hit(c, 1.0) for c in shared[it["source_id"]]])
            return 1.0 if ok else 0.0
        scorers[llm.name] = llm_score
    labels = [int(it["supported"]) for it in items]
    out = {"items": len(items), "supported": sum(labels), "threshold": threshold, "scorers": {}}
    for name, fn in scorers.items():
        scores = [fn(it) for it in items]
        cut = threshold if name == "lexical" else 0.5
        preds = [s >= cut for s in scores]
        kinds = {}
        for it, p, y in zip(items, preds, labels):
            k = kinds.setdefault(it["kind"], [0, 0])
            k[0] += p == bool(y)
            k[1] += 1
        out["scorers"][name] = {
            "auroc": auroc(scores, labels),
            "accuracy": round(sum(p == bool(y) for p, y in zip(preds, labels)) / len(items), 3),
            "false_accepts": [it["id"] for it, p, y in zip(items, preds, labels) if p and not y],
            "false_rejects": [it["id"] for it, p, y in zip(items, preds, labels) if not p and y],
            "accuracy_by_kind": {k: round(a / n, 3) for k, (a, n) in kinds.items()},
        }
    return out
