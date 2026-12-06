"""FastAPI version of the decision API (the design doc's choice). Same Service, same rules.

    pip install -e ".[api]"
    uvicorn resolver.api_fastapi:app --port 8000      # docs at http://127.0.0.1:8000/docs
"""
from __future__ import annotations

from typing import Literal

from fastapi import Body, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field

from . import playground_api as lab
from .service import ApiError, Service

app = FastAPI(title="G3 Support Resolver", version="0.1.0")
svc = Service()


class ResolveIn(BaseModel):
    model_config = ConfigDict(extra="forbid")     # a customer_id in the body is rejected (422)
    question: str = Field(min_length=1, max_length=2000)
    approach: Literal["A", "B"] = "B"


class ReleaseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: str
    approach: Literal["A", "B"] = "B"


def _call(fn, *args):
    try:
        return fn(*args)
    except ApiError as e:
        raise HTTPException(e.status, e.message)


@app.get("/health")
def health():
    return {"status": "ok", "model": svc.llm.name}


@app.post("/v1/resolve")
def resolve(body: ResolveIn, authorization: str | None = Header(default=None)):
    customer = _call(svc.customer_from_auth, authorization)
    return _call(svc.resolve, customer, body.question, body.approach)


@app.post("/v1/release/decide")
def release(body: ReleaseIn, authorization: str | None = Header(default=None)):
    _call(svc.require_admin, authorization)
    return _call(svc.release, body.run_id, body.approach)


# ---- Resolver Lab (learning UI); same routes and rules as the stdlib server, see playground_api.py ----
@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def lab_page():
    return HTMLResponse(lab.page(), headers=lab.PAGE_HEADERS)


@app.get("/v1/lab")
def lab_meta():
    return lab.meta(svc)


@app.post("/v1/lab/run")
def lab_run(body: dict = Body(...), authorization: str | None = Header(default=None)):
    return _call(lab.run, svc, authorization, body)


@app.get("/v1/lab/scoreboard")
def lab_scoreboard():
    return lab.scoreboard()


@app.post("/v1/lab/eval")
def lab_eval(body: dict = Body(...), authorization: str | None = Header(default=None)):
    return _call(lab.run_eval, svc, authorization, body)
