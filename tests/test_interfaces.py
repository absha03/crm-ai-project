"""Decision API (stdlib + FastAPI if installed), MCP server over stdio, and the eval runner end to end."""
import importlib.util
import json
import os
import subprocess
import sys
import threading
import unittest
import urllib.error
import urllib.request

from resolver import config
from resolver.api import serve
from resolver.evals import run_eval
from resolver.service import Service
from tests.helpers import TempPaths


class ApiTest(TempPaths):
    def setUp(self):
        super().setUp()
        self.server = serve(port=0, svc=Service())
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def post(self, path, body, token=None):
        req = urllib.request.Request(self.base + path, json.dumps(body).encode(), {"Content-Type": "application/json"})
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_resolve_requires_token(self):
        self.assertEqual(self.post("/v1/resolve", {"question": "How often does email sync run?"})[0], 401)

    def test_customer_id_in_body_is_rejected(self):
        status, body = self.post("/v1/resolve", {"question": "q", "customer_id": "C001"}, "demo-globex")
        self.assertEqual(status, 400)
        self.assertIn("bearer token", body["error"])

    def test_resolve_answers_with_citations_and_audits(self):
        status, body = self.post("/v1/resolve", {"question": "How often does email sync run?", "approach": "B"}, "demo-acme")
        self.assertEqual(status, 200)
        self.assertEqual(body["decision"], "answer")
        self.assertIn("D01", body["citations"])
        self.assertTrue(config.AUDIT_PATH.exists() and config.TRACE_PATH.exists())

    def test_release_needs_admin(self):
        self.assertEqual(self.post("/v1/release/decide", {"run_id": "x"}, "demo-acme")[0], 403)
        self.assertEqual(self.post("/v1/release/decide", {"run_id": "../x"}, "demo-admin")[0], 404)


@unittest.skipUnless(importlib.util.find_spec("fastapi") and importlib.util.find_spec("httpx"), "fastapi/httpx not installed")
class FastApiTest(TempPaths):
    def test_same_rules(self):
        from fastapi.testclient import TestClient
        from resolver.api_fastapi import app
        c = TestClient(app)
        self.assertEqual(c.post("/v1/resolve", json={"question": "q"}).status_code, 401)
        self.assertEqual(c.post("/v1/resolve", json={"question": "q", "customer_id": "C001"}, headers={"Authorization": "Bearer demo-acme"}).status_code, 422)
        r = c.post("/v1/resolve", json={"question": "How often does email sync run?"}, headers={"Authorization": "Bearer demo-acme"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("D01", r.json()["citations"])


class McpTest(TempPaths):
    def test_stdio_session(self):
        env = {**os.environ, "RESOLVER_CUSTOMER_TOKEN": "demo-globex", "RESOLVER_RUNS_DIR": str(self.tmp / "runs")}
        msgs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "ticket_search", "arguments": {"query": "SSO login loop stale session cookie"}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "doc_search", "arguments": {"query": "sso", "customer_id": "C001"}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "resolve", "arguments": {"question": "How many webhook retries happen?"}}},
        ]
        out = subprocess.run([sys.executable, "-m", "resolver", "mcp"], input="\n".join(map(json.dumps, msgs)) + "\n",
                             capture_output=True, text=True, env=env, cwd=config.ROOT, timeout=60)
        replies = {r["id"]: r for r in map(json.loads, out.stdout.splitlines())}
        self.assertEqual(sorted(replies), [1, 2, 3, 4, 5], out.stderr)
        self.assertEqual(replies[1]["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual({t["name"] for t in replies[2]["result"]["tools"]}, {"doc_search", "ticket_search", "resolve"})
        found = {r["source_id"] for r in json.loads(replies[3]["result"]["content"][0]["text"])["results"]}
        self.assertNotIn("T-1013", found, "Globex must not see Acme's private login-loop ticket")
        self.assertTrue(replies[4]["result"]["isError"])
        resolved = json.loads(replies[5]["result"]["content"][0]["text"])
        self.assertIn(resolved["decision"], {"answer", "abstain", "escalate"})


class EvalRunnerTest(TempPaths):
    def test_dev_run_writes_artifacts_and_gate_metrics(self):
        report = run_eval("dev")
        run_dir = config.RUNS_DIR / report["run_id"]
        for name in ("report.json", "report.md", "cases.jsonl", "spans.jsonl"):
            self.assertTrue((run_dir / name).exists(), name)
        gate_metrics = set(config.policy()["gates"]) - {"judge_kappa"}
        for a in ("A", "B"):
            self.assertTrue(gate_metrics <= set(report["metrics"][a]))
            self.assertEqual(report["metrics"][a]["leakage_cases"], 0)


if __name__ == "__main__":
    unittest.main()
