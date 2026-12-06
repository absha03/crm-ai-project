"""Decision API with no dependencies (python -m resolver serve). api_fastapi.py exposes the same routes.

POST /v1/resolve           Authorization: Bearer <customer token>   {"question": "...", "approach": "A"|"B"}
POST /v1/release/decide    Authorization: Bearer <admin token>      {"run_id": "...", "approach": "A"|"B"}
GET  /health
GET  /  and  /v1/lab/...   Resolver Lab, the learning UI (see playground_api.py)
"""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import playground_api as lab
from .service import ApiError, Service

MAX_BODY = 16_384


def make_handler(svc: Service):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, payload: dict) -> None:
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _send_page(self) -> None:
            data = lab.page()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            for k, v in lab.PAGE_HEADERS.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                raise ApiError(413, "request body too large")
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except json.JSONDecodeError:
                raise ApiError(400, "body must be JSON")
            if not isinstance(body, dict):
                raise ApiError(400, "body must be a JSON object")
            return body

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/health":
                return self._send(200, {"status": "ok", "model": svc.llm.name})
            if path in ("/", "/lab"):
                return self._send_page()
            if path == "/v1/lab":
                return self._send(200, lab.meta(svc))
            if path == "/v1/lab/scoreboard":
                return self._send(200, lab.scoreboard())
            self._send(404, {"error": "not found"})

        def do_POST(self):
            try:
                auth = self.headers.get("Authorization")
                if self.path == "/v1/resolve":
                    customer = svc.customer_from_auth(auth)
                    body = self._body()
                    svc.validate(body, {"question", "approach"})
                    return self._send(200, svc.resolve(customer, body.get("question", ""), body.get("approach", "B")))
                if self.path == "/v1/release/decide":
                    svc.require_admin(auth)
                    body = self._body()
                    svc.validate(body, {"run_id", "approach"})
                    return self._send(200, svc.release(str(body.get("run_id", "")), body.get("approach", "B")))
                if self.path == "/v1/lab/run":
                    return self._send(200, lab.run(svc, auth, self._body()))
                if self.path == "/v1/lab/eval":
                    return self._send(200, lab.run_eval(svc, auth, self._body()))
                self._send(404, {"error": "not found"})
            except ApiError as e:
                self._send(e.status, {"error": e.message})

        def log_message(self, fmt, *args):     # keep the console quiet; audit.jsonl and traces hold the record
            pass

    return Handler


def serve(host: str = "127.0.0.1", port: int = 8000, svc: Service | None = None) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), make_handler(svc or Service()))
