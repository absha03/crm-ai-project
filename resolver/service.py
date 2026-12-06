"""One service object behind the HTTP API, the FastAPI app and the MCP server."""
from __future__ import annotations

import json
import os

from . import config
from .approaches import run
from .decision import decide, release_decision
from .governance import audit, now
from .text import redact
from .llm import get_llm
from .retrieval import get_retriever
from .store import Store
from .tracing import Trace

MAX_QUESTION_CHARS = 2000


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


class Service:
    def __init__(self, llm=None, store: Store | None = None, retriever=None):
        self.store = store or Store()
        self.llm = llm or get_llm()
        self.retriever = retriever or get_retriever()   # RESOLVER_RETRIEVER or policy [runtime] retriever

    # ---- identity: the customer comes from the credential, never from the request body ----
    def customer_from_auth(self, authorization: str | None) -> str:
        token = (authorization or "").removeprefix("Bearer ").strip()
        customer = self.store.customer_for_token(token)
        if not customer:
            raise ApiError(401, "missing or unknown bearer token")
        return customer

    @staticmethod
    def require_admin(authorization: str | None) -> None:
        if (authorization or "").removeprefix("Bearer ").strip() != os.environ.get("RESOLVER_ADMIN_TOKEN", "demo-admin"):
            raise ApiError(403, "admin token required")

    @staticmethod
    def validate(body: dict, allowed: set[str]) -> None:
        if "customer_id" in body:
            raise ApiError(400, "customer_id is taken from the bearer token, not the request body")
        extra = set(body) - allowed
        if extra:
            raise ApiError(400, f"unexpected fields: {sorted(extra)}")

    # ---- decisions ----
    def resolve(self, customer_id: str, question: str, approach: str = "B", explain: bool = False) -> dict:
        """explain=True adds steps, spans and the customer's own retrieved passages (used by the Lab UI)."""
        if approach not in ("A", "B"):
            raise ApiError(400, "approach must be 'A' or 'B'")
        if not isinstance(question, str) or not question.strip() or len(question) > MAX_QUESTION_CHARS:
            raise ApiError(400, f"question must be 1-{MAX_QUESTION_CHARS} characters")
        scoped = self.store.for_customer(customer_id)
        trace = Trace("resolve", approach=approach, customer_id=customer_id)
        result = run(approach, scoped, question, self.llm, self.retriever, trace)
        with trace.span("decide") as s:
            out = decide(result, scoped)
            s.update(decision=out["decision"], risk=out["risk"], reason_codes=out["reason_codes"])
        spans = trace.end(config.TRACE_PATH)
        if "handoff" in out:          # internal tier: goes to the agent queue, never back to the customer
            out["handoff_id"] = self.escalate(customer_id, out.pop("handoff"))
        out["latency_ms"] = round(result.latency_ms, 1)
        if explain:
            out["explain"] = {
                "steps": result.steps, "verified": result.verified,
                # counts and scores only: claim text of an escalated draft must not reach the customer
                "claim_check": {k: v for k, v in (result.claim_check or {}).items() if k != "claims"} or None,
                # retrieved rows are already scoped to this customer; shared tickets are the redacted copies
                "retrieved": [h.as_dict(with_text=True) for h in result.retrieved],
                "spans": [{"name": s["name"], "duration_ms": s["duration_ms"], "attributes": s["attributes"]}
                          for s in spans if s["parent_id"] is not None],
            }
        audit({"event": "resolve", "customer_id": customer_id, "approach": approach, "question": question,
               "decision": out["decision"], "risk": out["risk"], "reason_codes": out["reason_codes"],
               "citations": out["citations"],
               "stale_flags": len(out["stale_flags"]), "trace_id": out["trace_id"], "model": self.llm.name})
        return out

    @staticmethod
    def escalate(customer_id: str, handoff: dict) -> str:
        """Append the handoff to the agent queue (a file here; a ticketing system in production). Claim text
        comes from the customer's own scope; it is redacted like the audit log."""
        handoff_id = f"H-{handoff['trace_id'][:12]}"
        for c in handoff["claims_to_verify"] + handoff["verified_claims"]:
            c["text"] = redact(c["text"])
        config.HANDOFF_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(config.HANDOFF_PATH, "a") as f:
            f.write(json.dumps({"handoff_id": handoff_id, "at": now(), "customer_id": customer_id, **handoff}) + "\n")
        return handoff_id

    def search(self, customer_id: str, query: str, kinds: tuple[str, ...], k: int = 5) -> list[dict]:
        scoped = self.store.for_customer(customer_id)
        return [h.as_dict() for h in self.retriever.search(scoped, query, max(1, min(int(k), 10)), kinds=kinds)]

    def release(self, run_id: str, approach: str) -> dict:
        path = config.RUNS_DIR / run_id / "report.json"
        if "/" in run_id or ".." in run_id or not path.exists():
            raise ApiError(404, f"no eval run {run_id!r}")
        out = release_decision(json.loads(path.read_text()), approach)
        audit({"event": "release_decision", "run_id": run_id, "approach": approach, "decision": out["decision"],
               "blockers": out["blockers"], "needs_review": out["needs_review"]})
        return out
