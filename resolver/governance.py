"""Governance: output guard, audit log, frozen test split, approvals, judge agreement.

Who decides what (see governance/README.md):
- row-level scope (store.py) decides what a customer can ever retrieve; the model cannot widen it
- the output guard decides whether an answer may leave the service
- SME labels decide judge reliability (kappa)
- the release owner's approval plus policy gates decide whether a version ships
"""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import json
from collections import Counter
from pathlib import Path

from . import config
from .store import ScopedStore
from .text import EMAIL, citations, redact


def sha256(data: str | bytes) -> str:
    return hashlib.sha256(data.encode() if isinstance(data, str) else data).hexdigest()


def file_hash(path: Path) -> str | None:
    return sha256(path.read_bytes()) if path.exists() else None


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


# ---------- runtime guard ----------
def output_guard(answer: str, question: str, scoped: ScopedStore) -> list[str]:
    """Defence in depth after the model: every citation and email must come from the customer's own scope."""
    violations = []
    visible = scoped.visible_source_ids()
    for c in citations(answer):
        if c not in visible:
            violations.append(f"citation {c} is outside the customer's scope")
    scope_text = " ".join(ch.text for ch in scoped.chunks()) + " " + question
    for email in set(EMAIL.findall(answer)):
        if email not in scope_text:
            violations.append("answer contains an email address not present in the customer's scope")
    return violations


# ---------- audit ----------
def audit(event: dict, path: Path | None = None) -> None:
    pol = config.policy()
    record = {"at": now(), "policy_version": pol["version"], **event}
    if "question" in record:
        q = record.pop("question")
        record["question_sha256"] = sha256(q)
        if pol["data"]["audit_store_question_text"]:
            record["question"] = redact(q)
    if "answer" in record:
        record["answer"] = redact(record["answer"])
    path = path or config.AUDIT_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(record) + "\n")


# ---------- frozen held-out split ----------
def load_golden(path: Path | None = None) -> list[dict]:
    path = path or config.GOLDEN_PATH
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _test_hash(cases: list[dict]) -> str:
    test = sorted((c for c in cases if c["split"] == "test"), key=lambda c: c["id"])
    return sha256(json.dumps(test, sort_keys=True))


def freeze_test(by: str) -> dict:
    cases = load_golden()
    lock = {"frozen_at": now(), "frozen_by": by, "test_cases": sum(c["split"] == "test" for c in cases),
            "test_sha256": _test_hash(cases)}
    config.TEST_LOCK_PATH.write_text(json.dumps(lock, indent=2) + "\n")
    return lock


def check_test_lock() -> tuple[bool, str]:
    if not config.TEST_LOCK_PATH.exists():
        return False, "test split is not frozen (run: python -m resolver freeze --by <name>)"
    lock = json.loads(config.TEST_LOCK_PATH.read_text())
    if lock["test_sha256"] != _test_hash(load_golden()):
        return False, "test split changed after it was frozen"
    return True, f"frozen {lock['frozen_at']} by {lock['frozen_by']}"


# ---------- approvals ----------
def approve(run_id: str, approach: str, by: str, role: str, note: str = "") -> dict:
    roles = config.policy()["release"]["roles"]
    if role not in roles:
        raise ValueError(f"role must be one of {roles}")
    rec = {"at": now(), "run_id": run_id, "approach": approach, "by": by, "role": role, "note": note}
    with open(config.APPROVALS_PATH, "a") as f:
        f.write(json.dumps(rec) + "\n")
    return rec


def approvals_for(run_id: str, approach: str) -> list[dict]:
    if not config.APPROVALS_PATH.exists():
        return []
    rows = [json.loads(line) for line in config.APPROVALS_PATH.read_text().splitlines() if line.strip()]
    return [r for r in rows if r["run_id"] == run_id and r["approach"] == approach]


# ---------- judge reliability ----------
def cohen_kappa(a: list[str], b: list[str]) -> float | None:
    if not a or len(a) != len(b):
        return None
    n = len(a)
    po = sum(x == y for x, y in zip(a, b)) / n
    ca, cb = Counter(a), Counter(b)
    pe = sum(ca[k] * cb[k] for k in set(a) | set(b)) / (n * n)
    return 1.0 if pe == 1 else round((po - pe) / (1 - pe), 3)


def judge_kappa(cases: list[dict], labels_path: Path | None = None) -> dict:
    """Compare judge risk labels with SME labels (CSV: case_id,approach,risk,labeler)."""
    labels_path = labels_path or config.HUMAN_LABELS_PATH
    if not labels_path.exists():
        return {"kappa": None, "n": 0, "note": f"no SME labels at {labels_path.name}"}
    with open(labels_path) as f:
        human = {(r["case_id"], r["approach"]): r["risk"] for r in csv.DictReader(f) if r.get("risk")}
    pairs = [(human[(c["case_id"], c["approach"])], c["judge"]["risk"]) for c in cases if (c["case_id"], c["approach"]) in human]
    if len(pairs) < 2:
        return {"kappa": None, "n": len(pairs), "note": "fewer than 2 labelled answers overlap this run"}
    k = cohen_kappa([p[0] for p in pairs], [p[1] for p in pairs])
    return {"kappa": k, "n": len(pairs), "note": "design doc asks for 40 labelled answers" if len(pairs) < 40 else ""}
