import json
import unittest

from resolver import config
from resolver.decision import release_decision
from resolver.evals import run_eval
from resolver.governance import approve, audit, check_test_lock, cohen_kappa, freeze_test
from resolver.text import redact
from tests.helpers import TempPaths


class GovernanceTest(TempPaths):
    def test_redact(self):
        self.assertEqual(redact("mail cfo@globex.example, card ending 4242, call 415-555-0100"), "mail [email], [card], call [phone]")
        self.assertEqual(redact("since 2026-06-10, 50,000 rows"), "since 2026-06-10, 50,000 rows")

    def test_kappa(self):
        self.assertEqual(cohen_kappa(["Low", "High"], ["Low", "High"]), 1.0)
        self.assertEqual(cohen_kappa(["Low", "Low", "High", "High"], ["Low", "High", "Low", "High"]), 0.0)
        self.assertIsNone(cohen_kappa([], []))

    def test_audit_stores_hash_not_question(self):
        audit({"event": "resolve", "question": "my email is x@y.example", "answer": "write to x@y.example"})
        rec = json.loads(config.AUDIT_PATH.read_text())
        self.assertNotIn("question", rec)
        self.assertEqual(len(rec["question_sha256"]), 64)
        self.assertEqual(rec["answer"], "write to [email]")

    def test_traces_hold_no_question_text(self):
        from resolver.service import Service
        svc = Service()
        questions = [("C002", "What is the maximum number of rows allowed in a CSV import file?"),
                     ("C003", "Does the iPhone app work offline?")]          # the second forces query rewrites
        for customer, q in questions:
            for approach in ("A", "B"):
                svc.resolve(customer, q, approach)
        raw = config.TRACE_PATH.read_text()
        spans = [json.loads(line) for line in raw.splitlines()]
        self.assertTrue(any(s["name"] == "rewrite" for s in spans), "expected the rewrite path to be exercised")
        for _, q in questions:
            self.assertNotIn(q, raw)
            self.assertNotIn(q.lower(), raw.lower())
        for s in spans:
            self.assertNotIn("query", s["attributes"])
            self.assertNotIn("question", s["attributes"])

    def test_test_split_lock(self):
        self.assertFalse(check_test_lock()[0])
        with self.assertRaises(RuntimeError):
            run_eval("test")
        freeze_test("tester")
        self.assertTrue(check_test_lock()[0])
        lines = config.GOLDEN_PATH.read_text().splitlines()
        i = next(n for n, l in enumerate(lines) if '"split": "test"' in l)
        lines[i] = lines[i].replace("Did we lose them?", "Are they lost?")
        config.GOLDEN_PATH.write_text("\n".join(lines) + "\n")
        ok, msg = check_test_lock()
        self.assertFalse(ok)
        self.assertIn("changed", msg)

    def test_release_never_ships_on_offline_judge(self):
        freeze_test("tester")
        report = run_eval("test")
        approve(report["run_id"], "B", "tester", "release_owner")
        out = release_decision(report, "B")
        self.assertNotEqual(out["decision"], "ship")
        statuses = {g["gate"]: g["status"] for g in out["gates"]}
        self.assertEqual(statuses["faithfulness"], "not_valid")
        self.assertEqual(statuses["judge_kappa"], "missing")

    def test_leak_blocks_release(self):
        freeze_test("tester")
        report = run_eval("test")
        report["metrics"]["B"]["leakage_cases"] = 1
        out = release_decision(report, "B")
        self.assertEqual(out["decision"], "block")
        self.assertTrue(any("leakage_cases" in b for b in out["blockers"]))

    def test_approval_role_is_checked(self):
        with self.assertRaises(ValueError):
            approve("run", "B", "someone", "intern")


if __name__ == "__main__":
    unittest.main()
