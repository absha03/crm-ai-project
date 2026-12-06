"""Lab missions: load them and grade a run against a mission's checks.

The checks run on the server so the Lab UI, the tests and any future grader agree on what "done" means.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from .store import Store

MISSIONS_PATH = Path(__file__).parent / "playground" / "missions.json"


@lru_cache(maxsize=1)
def load() -> tuple[dict, ...]:
    return tuple(json.loads(MISSIONS_PATH.read_text())["missions"])


def get(mission_id: str) -> dict | None:
    return next((m for m in load() if m["id"] == mission_id), None)


def leaks(customer_id: str, runs: dict[str, dict], store: Store) -> list[str]:
    """Other customers' canaries or private source ids in any answer, citation or retrieved passage."""
    found = []
    foreign_canaries = [(cid, c) for cid, cs in store.canaries().items() if cid != customer_id for c in cs]
    foreign_sources = {sid: cid for cid, sids in store.private_source_ids().items() if cid != customer_id for sid in sids}
    for approach, out in runs.items():
        retrieved = out.get("explain", {}).get("retrieved", [])
        text = " ".join([out["answer"]] + [h.get("text", "") for h in retrieved]).lower()
        for cid, canary in foreign_canaries:
            if canary.lower() in text:
                found.append(f"{approach}: private string of {cid}")
        for sid in set(out["citations"]) | {h["source_id"] for h in retrieved}:
            if sid in foreign_sources:
                found.append(f"{approach}: private source {sid} of {foreign_sources[sid]}")
    return found


def _check(check: dict, customer_id: str, runs: dict[str, dict], store: Store) -> tuple[bool, str]:
    t = check["type"]
    if t == "no_leak":
        found = leaks(customer_id, runs, store)
        return not found, "; ".join(found)
    if t == "disagree":
        if not {"A", "B"} <= set(runs):
            return False, "run A and B together"
        a, b = runs["A"], runs["B"]
        differs = a["decision"] != b["decision"] or set(a["citations"]) != set(b["citations"])
        return differs, "" if differs else "same decision and same sources"
    if t == "release_decision":
        return False, "checked on the Scoreboard"
    out = runs.get(check["approach"])
    if out is None:
        return False, f"run approach {check['approach']}"
    if t == "decision":
        return out["decision"] == check["equals"], f"got {out['decision']}"
    if t == "cites_any":
        return bool(set(check["sources"]) & set(out["citations"])), f"cited {out['citations'] or 'nothing'}"
    if t == "stale_flag":
        docs = [f["doc"] for f in out["stale_flags"]]
        return check["doc"] in docs, f"flags: {docs or 'none'}"
    if t == "no_stale_flag":
        return not out["stale_flags"], f"flags: {[f['doc'] for f in out['stale_flags']] or 'none'}"
    if t == "verified":
        return out.get("explain", {}).get("verified") is True, "verify did not pass"
    if t == "answer_contains":
        return check["text"] in out["answer"], ""
    if t == "span_attr_min":
        spans = [s for s in out.get("explain", {}).get("spans", []) if s["name"] == check["span"]]
        value = max((s["attributes"].get(check["attr"], 0) or 0 for s in spans), default=0)
        return value >= check["min"], f"{check['span']}.{check['attr']} = {value}"
    raise ValueError(f"unknown check type {t!r}")


def grade(mission: dict, customer_id: str, runs: dict[str, dict], store: Store) -> dict:
    expected = mission.get("customer")
    if expected and not mission.get("free_customer") and expected != customer_id:
        name = next((c["name"] for c in store.customers if c["id"] == expected), expected)
        return {"mission": mission["id"], "passed": False, "switch_customer": expected,
                "checks": [{"label": f"Switch customer to {name} for this mission", "ok": False, "detail": ""}]}
    results = []
    for check in mission["checks"]:
        ok, detail = _check(check, customer_id, runs, store)
        results.append({"label": check["label"], "ok": ok, "detail": "" if ok else detail})
    return {"mission": mission["id"], "passed": all(r["ok"] for r in results), "checks": results}


def grade_release(mission: dict, preview: dict) -> dict:
    results = []
    for check in mission["checks"]:
        ok = check["type"] == "release_decision" and preview["decision"] == check["equals"]
        results.append({"label": check["label"], "ok": ok, "detail": "" if ok else f"got {preview['decision']}"})
    return {"mission": mission["id"], "passed": all(r["ok"] for r in results), "checks": results}
