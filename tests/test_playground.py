"""Resolver Lab: every mission can be completed, the Lab keeps every isolation and governance rule, and the
page is self-contained. If you change the data, a prompt or a heuristic and a mission breaks, this fails."""
import importlib.util
import json
import threading
import unittest
import urllib.error
import urllib.request

from resolver import config, missions
from resolver.api import serve
from resolver.service import Service
from tests.helpers import TempPaths

CHECK_TYPES = {"decision", "cites_any", "stale_flag", "no_stale_flag", "verified", "answer_contains",
               "span_attr_min", "no_leak", "disagree", "release_decision"}


class MissionFileTest(unittest.TestCase):
    def test_missions_are_well_formed(self):
        ms = missions.load()
        customers = {c["id"] for c in Service().store.customers}
        self.assertEqual(len({m["id"] for m in ms}), len(ms), "mission ids must be unique")
        for m in ms:
            for key in ("id", "level", "title", "concept", "story", "checks", "hint", "takeaway", "read"):
                self.assertIn(key, m, f"{m.get('id')} is missing {key}")
            for c in m["checks"]:
                self.assertIn(c["type"], CHECK_TYPES, m["id"])
                self.assertTrue(c.get("label"), m["id"])
            if m.get("kind") != "eval":
                self.assertIn(m["customer"], customers, m["id"])
                self.assertTrue(set(m["approaches"]) <= {"A", "B"}, m["id"])
                self.assertTrue(m["question"] or m.get("example"), f"{m['id']} needs a question or an example")
            if "quiz" in m:
                self.assertLess(m["quiz"]["answer"], len(m["quiz"]["options"]), m["id"])


class LabTest(TempPaths):
    def setUp(self):
        super().setUp()
        self.svc = Service()
        self.server = serve(port=0, svc=self.svc)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.tokens = {c["id"]: c["demo_token"] for c in self.svc.store.customers}

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def call(self, path, body=None, token=None):
        req = urllib.request.Request(self.base + path, json.dumps(body).encode() if body is not None else None,
                                     {"Content-Type": "application/json"})
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req) as r:
                raw = r.read()
                return r.status, dict(r.headers), (json.loads(raw) if r.headers.get_content_type() == "application/json" else raw)
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), json.loads(e.read())

    def test_every_question_mission_can_be_completed(self):
        for m in missions.load():
            if m.get("kind") == "eval":
                continue
            with self.subTest(mission=m["id"]):
                body = {"question": m["question"] or m["example"], "approaches": m["approaches"], "mission": m["id"]}
                status, _, out = self.call("/v1/lab/run", body, self.tokens[m["customer"]])
                self.assertEqual(status, 200, out)
                failed = [c for c in out["mission_result"]["checks"] if not c["ok"]]
                self.assertTrue(out["mission_result"]["passed"], failed)

    def test_gatekeeper_mission_via_dev_eval(self):
        self.assertEqual(self.call("/v1/lab/scoreboard")[2], {"run": None})
        self.assertEqual(self.call("/v1/lab/eval", {"split": "dev"}, "demo-acme")[0], 403)
        status, _, out = self.call("/v1/lab/eval", {"split": "test"}, "demo-admin")
        self.assertEqual(status, 400)
        self.assertIn("CLI", out["error"])
        status, _, out = self.call("/v1/lab/eval", {"split": "dev", "mission": "m8-gatekeeper"}, "demo-admin")
        self.assertEqual(status, 200, out)
        self.assertTrue(out["mission_result"]["passed"])
        self.assertEqual(out["release_preview"]["B"]["decision"], "needs_review")
        board = self.call("/v1/lab/scoreboard")[2]
        self.assertEqual(board["run"]["run_id"], out["run"]["run_id"])
        dumped = json.dumps(board)                             # aggregates only: no per-case questions or answers
        for line in config.GOLDEN_PATH.read_text().splitlines():
            self.assertNotIn(json.loads(line)["question"], dumped)

    def test_lab_keeps_the_identity_rules(self):
        q = {"question": "How often does email sync run?", "approaches": ["B"]}
        self.assertEqual(self.call("/v1/lab/run", q)[0], 401)
        self.assertEqual(self.call("/v1/lab/run", {**q, "customer_id": "C001"}, "demo-globex")[0], 400)
        self.assertEqual(self.call("/v1/lab/run", {**q, "approaches": ["C"]}, "demo-globex")[0], 400)
        self.assertEqual(self.call("/v1/lab/run", {**q, "mission": "nope"}, "demo-globex")[0], 400)
        status, _, out = self.call("/v1/lab/run", {**q, "mission": "m3-stale-doc"}, "demo-acme")
        self.assertEqual(out["mission_result"]["switch_customer"], "C002")   # missions can't move you to another tenant

    def test_lab_runs_are_scoped_audited_and_traced_without_question_text(self):
        golden = [json.loads(line) for line in config.GOLDEN_PATH.read_text().splitlines()]
        for case in golden:
            status, _, out = self.call("/v1/lab/run", {"question": case["question"], "approaches": ["A", "B"]},
                                       self.tokens[case["customer_id"]])
            self.assertEqual(status, 200)
            self.assertEqual(missions.leaks(case["customer_id"], out["runs"], self.svc.store), [], case["id"])
            for run in out["runs"].values():
                self.assertNotIn(case["question"], json.dumps(run["explain"]["spans"]))
        audit = config.AUDIT_PATH.read_text()
        self.assertEqual(len(audit.splitlines()), 2 * len(golden))
        self.assertNotIn(golden[0]["question"], audit)
        self.assertNotIn(golden[0]["question"], config.TRACE_PATH.read_text())

    def test_page_is_self_contained(self):
        status, headers, html = self.call("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        text = html.decode()
        self.assertIn("<title>Resolver Lab</title>", text)
        for external in ("http://", "https://", "//cdn", "src=\"http"):
            self.assertNotIn(external, text.replace("http://127.0.0.1", ""), "the Lab must work offline with no CDN")
        meta = self.call("/v1/lab")[2]
        self.assertEqual(len(meta["missions"]), len(missions.load()))
        self.assertEqual({c["id"] for c in meta["customers"]}, set(self.tokens))


class PrettyTest(TempPaths):
    def test_cli_render_shows_decision_trace_and_evidence(self):
        from resolver.pretty import render
        svc = Service()
        outs = {a: svc.resolve("C002", "Does Pipewise support OIDC single sign-on, or only SAML?", a, explain=True) for a in "AB"}
        text = render(outs, "Globex", svc.llm.name)
        for needle in ("Approach A", "Approach B", "ANSWER", "stale_check", "T-1008", "flagged for review", "trace_id"):
            self.assertIn(needle, text)


@unittest.skipUnless(importlib.util.find_spec("fastapi") and importlib.util.find_spec("httpx"), "fastapi/httpx not installed")
class FastApiLabTest(TempPaths):
    def test_same_lab_routes(self):
        from fastapi.testclient import TestClient
        from resolver.api_fastapi import app
        c = TestClient(app)
        r = c.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("default-src 'none'", r.headers["content-security-policy"])
        self.assertEqual(len(c.get("/v1/lab").json()["missions"]), len(missions.load()))
        body = {"question": "How often does email sync run?", "approaches": ["B"], "mission": "m1-first-answer"}
        self.assertEqual(c.post("/v1/lab/run", json=body).status_code, 401)
        self.assertEqual(c.post("/v1/lab/run", json={**body, "customer_id": "C001"}, headers={"Authorization": "Bearer demo-acme"}).status_code, 400)
        r = c.post("/v1/lab/run", json=body, headers={"Authorization": "Bearer demo-acme"})
        self.assertTrue(r.json()["mission_result"]["passed"])
        self.assertEqual(c.post("/v1/lab/eval", json={"split": "dev"}, headers={"Authorization": "Bearer demo-acme"}).status_code, 403)


if __name__ == "__main__":
    unittest.main()
