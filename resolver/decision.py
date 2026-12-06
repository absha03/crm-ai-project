"""Two decisions the service makes.

1. Per question: answer, abstain, or escalate to a human agent, with a runtime risk label.
2. Per release: ship, block, or needs_review, from policy gates on the frozen test split.
"""
from __future__ import annotations

import json
import operator

from . import config
from .approaches import Result
from .governance import approvals_for, check_test_lock, output_guard
from .store import ScopedStore
from .text import citations, sentences

WITHHELD = "This answer was withheld and passed to a support agent for review."
OPS = {">=": operator.ge, "<=": operator.le, "==": operator.eq}


# Reason codes: one per hard rule, so the audit log and dashboards show which gate fired.
ABSTAIN_CODES = {"abstain:no_relevant_evidence": "no_relevant_evidence", "abstain:model_declined": "model_declined",
                 "abstain:verification_failed": "verification_failed"}


def decide(result: Result, scoped: ScopedStore) -> dict:
    """Hard rules in a fixed order; the first that fires decides. Every rule adds a reason code.

    The returned dict has two tiers: everything except `handoff` may go to the customer; `handoff` is for
    the support agent who picks up an escalation and must be removed before responding (service.py does)."""
    reasons: list[str] = []
    codes: list[str] = []
    violations = output_guard(result.answer, result.question, scoped)
    cc = result.claim_check if not result.abstained else None
    uncited = [s for s in sentences(result.answer) if not citations(s)] if not result.abstained else []
    if violations:
        decision, risk, answer = "escalate", "High", WITHHELD
        reasons += violations
        codes += sorted({"scope_violation" if v.startswith("citation") else "foreign_email" for v in violations})
    elif result.abstained:
        decision, risk, answer = "abstain", "Low", result.answer
        reasons.append("insufficient evidence in the customer's scope")
        codes += [ABSTAIN_CODES[x] for x in result.steps if x in ABSTAIN_CODES] or ["model_declined"]
    elif uncited or result.verified is False or (cc is not None and not cc["passed"]):
        decision, risk, answer = "escalate", "High", WITHHELD
        if uncited:
            reasons.append(f"{len(uncited)} uncited sentence(s)")
            codes.append("uncited_sentence")
        if result.verified is False:
            reasons.append("draft failed verification")
            codes.append("verification_failed")
        if cc is not None and cc["critical"]:
            reasons.append(f"{cc['critical']} claim(s) state a number or name the cited source does not contain")
            codes.append("critical_mismatch")
        if cc is not None and cc["unsupported"]:
            reasons.append(f"{cc['unsupported']} claim(s) below support {cc['threshold']} (weakest {cc['min_support']})")
            codes.append("unsupported_claim")
    elif result.stale_flags:
        decision, risk, answer = "answer", "Medium", result.answer
        reasons.append("a newer ticket contradicts the docs; docs flagged for review")
        codes.append("stale_doc")
    else:
        decision, risk, answer = "answer", "Low", result.answer
        codes.append("verified")
    out = {"decision": decision, "risk": risk, "reasons": reasons, "reason_codes": codes, "answer": answer,
           "citations": citations(answer), "stale_flags": result.stale_flags,
           "approach": result.approach, "trace_id": result.trace_id,
           "policy_version": config.policy()["version"]}
    if decision == "escalate":
        out["handoff"] = handoff(result, codes)
    return out


CHECKS = {
    "scope_violation": "Security review first: the draft cited a source outside this customer's scope. Do not send it; open an isolation incident with the trace id.",
    "foreign_email": "Security review first: the draft contains an email address that is not in this customer's data.",
    "critical_mismatch": "Confirm each listed number or name (see 'missing') against the current docs or plan limits before replying; the cited passage does not contain it.",
    "unsupported_claim": "Check each listed claim against its cited passage. If the passage supports it, add the pair to evals/claim_checks.jsonl as a supported example; if not, answer without it.",
    "uncited_sentence": "Find a passage for each uncited sentence or leave the sentence out.",
    "verification_failed": "The model's own verification rejected the draft; answer from the retrieved passages directly.",
}


def handoff(result: Result, codes: list[str]) -> dict:
    """What a support agent needs to finish an escalated case without re-running it: what was tried, what
    evidence was found, which claims could not be verified, and what to check. Internal only."""
    cc = result.claim_check or {"claims": []}
    return {
        "reason_codes": codes,
        "tried": result.steps,
        "evidence": list(dict.fromkeys(h.chunk.source_id for h in result.retrieved)),
        "stripped_citations": result.stripped_citations,
        "claims_to_verify": [dict(c) for c in cc["claims"] if c["status"] != "verified"],
        "verified_claims": [dict(c) for c in cc["claims"] if c["status"] == "verified"],
        "suggested_checks": [CHECKS[c] for c in codes if c in CHECKS]
                            + ["After replying, add the question and the correct answer to evals/golden.jsonl so the next eval covers it."],
        "trace_id": result.trace_id,
    }


def release_decision(report: dict, approach: str) -> dict:
    """Gate a candidate on a finished eval run. Never returns 'ship' without frozen test data,
    an LLM judge, measured judge agreement and a release-owner approval."""
    pol = config.policy()
    metrics = report["metrics"].get(approach)
    if metrics is None:
        raise KeyError(f"run {report['run_id']} has no results for approach {approach}")
    gates, blockers, review = [], [], []

    if report["split"] != pol["release_split"]:
        review.append(f"run used split '{report['split']}', release needs '{pol['release_split']}'")
    ok, msg = check_test_lock()
    if not ok:
        review.append(msg)
    elif report.get("test_sha256") and report["test_sha256"] != json.loads(config.TEST_LOCK_PATH.read_text())["test_sha256"]:
        review.append("run was made on a different test split than the frozen one")
    llm_judge = report["judge"].startswith("openai")

    values = dict(metrics)
    values["judge_kappa"] = report.get("judge_agreement", {}).get("kappa")
    for name, g in pol["gates"].items():
        value = values.get(name)
        if g.get("needs_llm_judge") and not llm_judge:
            status = "not_valid"   # heuristic judge numbers are plumbing checks, not evidence
        elif value is None:
            status = "missing"
        else:
            status = "pass" if OPS[g["op"]](value, g["value"]) else "fail"
        gates.append({"gate": name, "value": value, "target": f"{g['op']} {g['value']}", "status": status, "hard": g.get("hard", False)})
        if status == "fail":
            # every failed gate blocks; 'hard' gates (leakage) may never be waived by changing the policy for a release
            blockers.append(f"{name} {value} fails {g['op']} {g['value']}" + (" (hard gate)" if g.get("hard") else ""))
        elif status in ("missing", "not_valid"):
            review.append(f"{name}: {status}")

    roles = {a["role"] for a in approvals_for(report["run_id"], approach)}
    missing_roles = [r for r in pol["release"]["required_approver_roles"] if r not in roles]
    if missing_roles:
        review.append(f"missing approval from: {', '.join(missing_roles)}")

    decision = "block" if blockers else "needs_review" if review else "ship"
    return {"run_id": report["run_id"], "approach": approach, "decision": decision, "blockers": blockers,
            "needs_review": review, "gates": gates, "policy_version": pol["version"]}
