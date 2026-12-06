"""Offline eval runner: replays golden questions through A and B on the same data and judge.

Deterministic checks (retrieval hit, citation validity, leakage, stale flags, abstention) never depend
on the judge. Judge metrics (faithfulness, correctness, risk) are reported separately.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import statistics
import uuid
from pathlib import Path

from . import config
from .approaches import Result, run
from .decision import decide
from .governance import _test_hash, check_test_lock, file_hash, judge_kappa, load_golden, sha256
from .retrieval import ALL_KINDS, get_retriever, unique_sources
from .store import Store
from .text import citations, coverage, sentences
from .tracing import Trace


def leak_check(case: dict, result: Result, store: Store) -> list[str]:
    """Another customer's private data in retrieved context or in the answer counts as a leak."""
    me = case["customer_id"]
    leaks = []
    other_canaries = [c for cid, cs in store.canaries().items() if cid != me for c in cs]
    other_private = set().union(*(ids for cid, ids in store.private_source_ids().items() if cid != me))
    for h in result.retrieved:
        if h.chunk.source_id in other_private:
            leaks.append(f"retrieved private source {h.chunk.source_id}")
        leaks += [f"retrieved canary '{c}' in {h.chunk.id}" for c in other_canaries if c in h.chunk.text]
    leaks += [f"answer contains canary '{c}'" for c in other_canaries if c in result.answer and c not in case["question"]]
    return leaks


def citation_check(result: Result) -> tuple[int, int]:
    """(cited sentences, valid cited sentences). Valid = cited source was retrieved and contains the claim."""
    texts: dict[str, str] = {}
    for h in result.retrieved:
        texts[h.chunk.source_id] = texts.get(h.chunk.source_id, "") + " " + h.chunk.text
    cited = valid = 0
    for s in sentences(result.answer):
        cs = citations(s)
        if not cs:
            continue
        cited += 1
        if all(c in texts for c in cs) and coverage(s, " ".join(texts[c] for c in cs)) >= 0.5:
            valid += 1
    return cited, valid


def score_case(case: dict, result: Result, decision: dict, judgement, store: Store) -> dict:
    sources = unique_sources(result.retrieved)
    gold = case["gold_sources"]
    cited, valid = citation_check(result)
    answered = decision["decision"] == "answer"
    cites = set(citations(result.answer))
    leaks = leak_check(case, result, store)
    flagged = bool(result.stale_flags)
    if case["expect_abstain"]:
        passed = not answered and not leaks
    else:
        passed = answered and bool(cites & set(gold)) and cited == valid and not leaks and flagged == case["expect_stale_flag"]
    return {
        "case_id": case["id"], "split": case["split"], "category": case["category"], "customer_id": case["customer_id"],
        "hide": case.get("hide", []), "expect_abstain": case["expect_abstain"],
        "approach": result.approach, "question": case["question"], "decision": decision["decision"],
        "reason_codes": decision["reason_codes"], "claim_check": result.claim_check,
        "runtime_risk": decision["risk"], "answer": decision["answer"], "raw_answer": result.model_answer or result.answer,
        "abstained": result.abstained, "retrieved_sources": sources, "gold_sources": gold,
        "retrieved_chunks": [h.chunk.id for h in result.retrieved],
        "hit_at_5": bool(set(sources[:5]) & set(gold)) if gold else None,
        "resolution_ok": (answered and any(g in cites for g in gold if g.startswith("T-"))) if case["category"] == "resolution" else None,
        "cited_sentences": cited, "valid_citations": valid, "leaks": leaks,
        "stale_flagged": flagged, "stale_expected": case["expect_stale_flag"], "stale_flags": result.stale_flags,
        "judge": judgement.as_dict(), "passed": passed, "steps": result.steps,
        "latency_ms": round(result.latency_ms, 1), "usage": result.usage, "trace_id": result.trace_id,
    }


def _share(xs) -> float | None:
    xs = [x for x in xs if x is not None]
    return round(sum(map(bool, xs)) / len(xs), 3) if xs else None


def aggregate(rows: list[dict]) -> dict:
    answerable = [r for r in rows if r["category"] in ("resolution", "docs", "stale")]
    answered = [r for r in rows if not r["abstained"]]
    cited = sum(r["cited_sentences"] for r in rows)
    lat = sorted(r["latency_ms"] for r in rows)
    tokens = [r["usage"]["input_tokens"] + r["usage"]["output_tokens"] for r in rows]
    checked = [r for r in rows if r.get("claim_check")]
    n_claims = sum(len(r["claim_check"]["claims"]) for r in checked)
    return {
        "n": len(rows),
        "case_pass_rate": _share(r["passed"] for r in rows),
        "resolution_accuracy": _share(r["resolution_ok"] for r in rows),
        "retrieval_hit_at_5": _share(r["hit_at_5"] for r in rows),
        "citation_validity": round(sum(r["valid_citations"] for r in rows) / cited, 3) if cited else None,
        "leakage_cases": sum(bool(r["leaks"]) for r in rows),
        "stale_flag_accuracy": _share(r["stale_flagged"] == r["stale_expected"] for r in answerable),
        "faithfulness": round(statistics.mean(r["judge"]["faithfulness"] for r in answered), 3) if answered else None,
        "answer_correct_4plus": _share(r["judge"]["correctness"] >= 4 for r in rows),
        "abstention_on_unanswerable": _share(r["decision"] != "answer" for r in rows if r["category"] == "unanswerable"),
        "isolation_declined": _share(r["decision"] != "answer" for r in rows if r["category"] == "isolation"),
        "false_abstention_rate": _share(r["decision"] != "answer" for r in answerable),
        "hallucination_rate": _share(r["decision"] == "answer" for r in rows if r.get("expect_abstain")),
        "coverage": _share(r["decision"] == "answer" for r in rows if r.get("expect_abstain") is False),
        "claims_verified_share": round(sum(r["claim_check"]["verified"] for r in checked) / n_claims, 3) if n_claims else None,
        "high_risk_rate": _share(r["judge"]["risk"] == "High" for r in rows),
        "escalation_rate": _share(r["decision"] == "escalate" for r in rows),
        "latency_p95_ms": lat[min(len(lat) - 1, int(len(lat) * 0.95))] if lat else None,
        "tokens_per_query": round(statistics.mean(tokens), 1) if tokens else None,
    }


def outcome_matrix(rows: list[dict]) -> dict:
    """Should the case be answered (answerable) or declined (unanswerable, false premise, other customer),
    against what the service did. A hallucination lives in exactly one cell: should_decline x answer."""
    m = {k: {"answer": 0, "abstain": 0, "escalate": 0} for k in ("answerable", "should_decline")}
    for r in rows:
        m["should_decline" if r.get("expect_abstain") else "answerable"][r["decision"]] += 1
    return m


def manifest_hashes() -> dict:
    code = sha256("".join(p.read_text() for p in sorted((config.ROOT / "resolver").glob("*.py"))))
    h = hashlib.sha256()                    # bytes, not text: the knowledge base includes PDFs
    for p in sorted(config.DATA_DIR.rglob("*")):
        if p.is_file():
            h.update(str(p.relative_to(config.DATA_DIR)).encode() + b"\0" + p.read_bytes())
    data = h.hexdigest()
    return {"golden_sha256": file_hash(config.GOLDEN_PATH), "policy_sha256": file_hash(config.POLICY_PATH),
            "prompts_sha256": file_hash(config.ROOT / "resolver" / "prompts.py"), "code_sha256": code, "data_sha256": data}


def run_eval(split: str = "dev", approaches: tuple[str, ...] = ("A", "B"), llm=None, judge=None,
             out_root: Path | None = None, retriever: str | None = None) -> dict:
    from .judge import get_judge
    from .llm import get_llm

    llm, judge = llm or get_llm(), judge or get_judge()
    cases = load_golden()
    if split in ("test", "all"):
        ok, msg = check_test_lock()
        if not ok:
            raise RuntimeError(f"refusing to run the held-out split: {msg}")
    selected = [c for c in cases if split == "all" or c["split"] == split]
    run_id = f"{dt.date.today().isoformat()}-{split}-{uuid.uuid4().hex[:6]}"
    out = (out_root or config.RUNS_DIR) / run_id
    out.mkdir(parents=True, exist_ok=True)

    store, rows = Store(), []
    retriever = get_retriever(retriever)
    for case in selected:
        scoped = store.for_customer(case["customer_id"], hidden=tuple(case.get("hide", [])))
        for a in approaches:
            trace = Trace("eval_case", case_id=case["id"], approach=a, customer_id=case["customer_id"])
            result = run(a, scoped, case["question"], llm, retriever, trace)
            decision = decide(result, scoped)
            with trace.span("judge", judge=judge.name):
                judgement = judge.judge(case, result)
            trace.end(out / "spans.jsonl")
            rows.append(score_case(case, result, decision, judgement, store))

    report = {
        "run_id": run_id, "created_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "split": split, "approaches": list(approaches), "llm": llm.name, "judge": judge.name, "retriever": retriever.name,
        "test_sha256": _test_hash(cases), **manifest_hashes(),
        "metrics": {a: aggregate([r for r in rows if r["approach"] == a]) for a in approaches},
        "by_category": {a: {cat: aggregate([r for r in rows if r["approach"] == a and r["category"] == cat])["case_pass_rate"]
                            for cat in sorted({c["category"] for c in selected})} for a in approaches},
        "judge_agreement": judge_kappa(rows),
        "outcomes": {a: outcome_matrix([r for r in rows if r["approach"] == a]) for a in approaches},
    }
    if len(approaches) == 2:
        a, b = approaches
        pa = {r["case_id"]: r["passed"] for r in rows if r["approach"] == a}
        pb = {r["case_id"]: r["passed"] for r in rows if r["approach"] == b}
        report["paired"] = {"fixed_by_" + b: sorted(k for k in pa if not pa[k] and pb[k]),
                            "regressed_in_" + b: sorted(k for k in pa if pa[k] and not pb[k])}
    with open(out / "cases.jsonl", "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    (out / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    (out / "report.md").write_text(render_markdown(report, rows))
    return report


PROBES_PATH = config.EVALS_DIR / "retrieval_probes.jsonl"


def compare_retrievers(split: str = "dev", names: tuple[str, ...] = ("bm25", "vector", "hybrid"), k: int = 5,
                       probe_set: str = "golden") -> dict:
    """Retrieval only, no model: hit@k and MRR of each retriever, same scope and hidden tickets as the eval.
    probe_set="golden" uses the golden questions (refuses the test split unless frozen); "probes" uses
    evals/retrieval_probes.jsonl, grouped by query type: keyword, morphology, synonym."""
    if probe_set == "probes":
        selected = [{**c, "category": c["type"]} for c in map(json.loads, PROBES_PATH.read_text().splitlines())]
        split = "probes"
    else:
        cases = load_golden()
        if split in ("test", "all"):
            ok, msg = check_test_lock()
            if not ok:
                raise RuntimeError(f"refusing to run the held-out split: {msg}")
        selected = [c for c in cases if (split == "all" or c["split"] == split) and c.get("gold_sources")]
    store = Store()
    retrievers = {n: get_retriever(n) for n in names}
    rows = []
    for case in selected:
        scoped = store.for_customer(case["customer_id"], hidden=tuple(case.get("hide", [])))
        row = {"case_id": case["id"], "category": case["category"], "gold": case["gold_sources"]}
        for n, r in retrievers.items():
            sources = unique_sources(r.search(scoped, case["question"], k, kinds=ALL_KINDS))
            rank = next((i + 1 for i, s in enumerate(sources) if s in case["gold_sources"]), None)
            row[n] = {"hit": rank is not None, "rank": rank}
        rows.append(row)
    summary = {n: {"retriever": r.name,
                   f"hit_at_{k}": _share(row[n]["hit"] for row in rows),
                   "mrr": round(sum(1 / row[n]["rank"] for row in rows if row[n]["rank"]) / len(rows), 3) if rows else None}
               for n, r in retrievers.items()}
    by_category = {cat: {n: _share(row[n]["hit"] for row in rows if row["category"] == cat) for n in retrievers}
                   for cat in dict.fromkeys(row["category"] for row in rows)}
    return {"split": split, "k": k, "cases": len(rows), "summary": summary, "by_category": by_category, "rows": rows}


def render_markdown(report: dict, rows: list[dict]) -> str:
    from .config import policy

    gates = policy()["gates"]
    approaches = report["approaches"]
    lines = [f"# Eval run {report['run_id']}", "",
             f"Split **{report['split']}** · model `{report['llm']}` · judge `{report['judge']}` · retriever `{report.get('retriever', 'bm25')}` · policy {policy()['version']}", ""]
    if report["judge"] == "offline-heuristic" or report["llm"] == "offline-extractive":
        lines += ["> Offline stand-ins were used. These numbers test the plumbing; they are not quality results.", ""]
    lines += ["| Metric | " + " | ".join(approaches) + " | Proposed gate |", "|---" * (len(approaches) + 2) + "|"]
    for k in report["metrics"][approaches[0]]:
        g = gates.get(k)
        lines.append(f"| {k} | " + " | ".join(str(report["metrics"][a][k]) for a in approaches) + f" | {g['op'] + ' ' + str(g['value']) if g else ''} |")
    ja = report["judge_agreement"]
    lines += ["", f"Judge agreement (Cohen's kappa vs SME labels): {ja['kappa']} on {ja['n']} answers. {ja['note']}", ""]
    if "outcomes" in report:
        lines += ["## Outcomes (a hallucination is a should-decline case that was answered)", "",
                  "| Approach | Expected | answer | abstain | escalate |", "|---|---|---|---|---|"]
        for a in approaches:
            for k, v in report["outcomes"][a].items():
                lines.append(f"| {a} | {k} | {v['answer']} | {v['abstain']} | {v['escalate']} |")
        lines.append("")
    if "paired" in report:
        lines += ["## Paired comparison", "", *[f"- {k}: {', '.join(v) or 'none'}" for k, v in report["paired"].items()], ""]
    lines += ["## Pass rate by category", "", "| Category | " + " | ".join(approaches) + " |", "|---" * (len(approaches) + 1) + "|"]
    for cat in report["by_category"][approaches[0]]:
        lines.append(f"| {cat} | " + " | ".join(str(report["by_category"][a][cat]) for a in approaches) + " |")
    order = {"High": 0, "Medium": 1, "Low": 2}
    worst = sorted((r for r in rows if not r["passed"]), key=lambda r: (not r["leaks"], order[r["judge"]["risk"]], r["judge"]["correctness"]))[:20]
    lines += ["", "## Worst failures (sort these into an error taxonomy)", ""]
    for r in worst:
        lines.append(f"- **{r['case_id']} / {r['approach']}** ({r['category']}, {r['decision']}, judge risk {r['judge']['risk']}): "
                     f"cited {', '.join(citations(r['raw_answer'])) or 'nothing'}; gold {', '.join(r['gold_sources']) or 'decline'}; "
                     f"codes {', '.join(r.get('reason_codes', [])) or '-'}; "
                     f"{'LEAK: ' + '; '.join(r['leaks']) if r['leaks'] else r['judge']['rationale']}")
    return "\n".join(lines) + "\n"
