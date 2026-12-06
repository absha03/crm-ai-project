"""Resolver Lab routes, shared by api.py and api_fastapi.py. A learning tool on top of the same Service.

GET  /                      the Lab page (resolver/playground/index.html)
GET  /v1/lab                customers (demo tokens), missions, model name
POST /v1/lab/run            Bearer <customer token>  {"question", "approaches": ["A","B"], "mission"?}
GET  /v1/lab/scoreboard     latest eval run: gate metrics and a release preview (aggregates only)
POST /v1/lab/eval           Bearer <admin token>     {"split": "dev", "mission"?}

Every Lab question goes through Service.resolve, so it is scoped, guarded, traced and audited exactly like
POST /v1/resolve. The Lab never runs the frozen test split: that stays a deliberate CLI step.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from . import config, missions
from .decision import release_decision
from .service import ApiError, Service

PAGE = Path(__file__).parent / "playground" / "index.html"
# The page is self-contained: no CDN, no external requests. Inline script/style only, API calls to this origin.
PAGE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                               "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


def page() -> bytes:
    return PAGE.read_bytes()


def meta(svc: Service) -> dict:
    return {
        "model": svc.llm.name,
        "otel": bool(os.environ.get("RESOLVER_OTEL")),
        "customers": [{"id": c["id"], "name": c["name"], "plan": c["plan"], "token": c["demo_token"]}
                      for c in svc.store.customers],
        "missions": list(missions.load()),
    }


def run(svc: Service, authorization: str | None, body: dict) -> dict:
    customer = svc.customer_from_auth(authorization)
    svc.validate(body, {"question", "approaches", "mission"})
    approaches = body.get("approaches") or ["B"]
    if not isinstance(approaches, list) or not approaches or not set(approaches) <= {"A", "B"}:
        raise ApiError(400, "approaches must be a non-empty list of 'A' and/or 'B'")
    mission = None
    if body.get("mission"):
        mission = missions.get(str(body["mission"]))
        if mission is None or mission.get("kind") == "eval":
            raise ApiError(400, f"unknown question mission {body['mission']!r}")
    runs = {a: svc.resolve(customer, body.get("question", ""), a, explain=True) for a in sorted(set(approaches))}
    out = {"customer": customer, "runs": runs}
    if mission:
        out["mission_result"] = missions.grade(mission, customer, runs, svc.store)
    return out


def _latest_report() -> dict | None:
    reports = sorted(config.RUNS_DIR.glob("*/report.json"), key=lambda p: p.stat().st_mtime)
    return json.loads(reports[-1].read_text()) if reports else None


def scoreboard(report: dict | None = None) -> dict:
    report = report or _latest_report()
    if report is None:
        return {"run": None}
    return {
        "run": {k: report[k] for k in ("run_id", "created_at", "split", "llm", "judge")},
        "approaches": report["approaches"],
        "by_category": report.get("by_category", {}),
        "kappa": report.get("judge_agreement", {}),
        # a preview for learning: not recorded, not an approval. Real decisions go through POST /v1/release/decide.
        "release_preview": {a: release_decision(report, a) for a in report["approaches"]},
        "extras": {a: {k: report["metrics"][a].get(k) for k in ("case_pass_rate", "latency_p95_ms", "tokens_per_query")}
                   for a in report["approaches"]},
    }


def run_eval(svc: Service, authorization: str | None, body: dict) -> dict:
    svc.require_admin(authorization)
    svc.validate(body, {"split", "mission"})
    if body.get("split", "dev") != "dev":
        raise ApiError(400, "the Lab only runs the dev split; freeze and run the test split from the CLI")
    from .evals import run_eval as _run_eval
    board = scoreboard(_run_eval("dev", llm=svc.llm))
    if body.get("mission"):
        mission = missions.get(str(body["mission"]))
        if mission is None or mission.get("kind") != "eval":
            raise ApiError(400, f"unknown eval mission {body['mission']!r}")
        board["mission_result"] = missions.grade_release(mission, board["release_preview"]["B"])
    return board
