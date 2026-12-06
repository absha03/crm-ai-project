"""Claim-level fact check, invented-citation stripping, reason codes, the escalation handoff (internal tier),
the risk-coverage sweep and the checker's own AUROC."""
import json
import unittest

from resolver import config
from resolver.approaches import Result, run
from resolver.calibrate import auroc, sweep, verifier_eval
from resolver.claims import check_answer, specifics, split_claims, strip_unretrieved
from resolver.decision import WITHHELD, decide
from resolver.evals import outcome_matrix, run_eval
from resolver.llm import Draft, OfflineLLM
from resolver.retrieval import Hit
from resolver.service import Service
from resolver.store import Chunk, Store
from resolver.tracing import Trace
from tests.helpers import TempPaths

D05 = Hit(Chunk("D05#1", "D05", "doc", "Webhooks", "Failed webhook deliveries are retried 3 times at 10 minute intervals. "
                "A delivery fails when your endpoint does not return a 2xx status within 10 seconds.", "2026-01-10", "all"), 1.0)
D03 = Hit(Chunk("D03#0", "D03", "doc", "Single sign-on", "Pipewise supports single sign-on through SAML 2.0 only. "
                "SSO is available on the Growth and Enterprise plans.", "2026-01-10", "all"), 1.0)


class ClaimCheckTest(unittest.TestCase):
    T = 0.6

    def test_sentences_split_into_checkable_clauses(self):
        self.assertEqual(split_claims("Deliveries are retried 3 times; each retry waits 10 minutes. [D05]"),
                         ["Deliveries are retried 3 times", "each retry waits 10 minutes"])
        self.assertEqual(split_claims("Open Settings and Email. [D01]"), ["Open Settings and Email"])   # no tiny fragments

    def test_supported_answer_passes(self):
        cc = check_answer("Failed webhook deliveries are retried 3 times at 10 minute intervals. [D05]", [D05], self.T)
        self.assertTrue(cc["passed"])
        self.assertEqual(cc["verified"], 1)

    def test_weakest_claim_fails_the_whole_answer(self):
        text = ("Failed webhook deliveries are retried 3 times at 10 minute intervals. [D05] "
                "You can replay any delivery from the webhook log dashboard for a week. [D05]")
        cc = check_answer(text, [D05], self.T)
        self.assertFalse(cc["passed"])
        self.assertEqual((cc["verified"], cc["unsupported"]), (1, 1))
        self.assertLess(cc["min_support"], self.T)

    def test_wrong_number_is_critical_even_with_high_coverage(self):
        cc = check_answer("Failed webhook deliveries are retried 5 times at 10 minute intervals. [D05]", [D05], self.T)
        self.assertEqual((cc["critical"], cc["claims"][0]["missing"]), (1, ["5"]))

    def test_swapped_name_is_critical(self):
        cc = check_answer("SSO is available on the Starter and Enterprise plans. [D03]", [D03], self.T)
        self.assertEqual(cc["claims"][0]["status"], "critical")
        self.assertIn("starter", cc["claims"][0]["missing"])
        self.assertNotIn("pipewise", specifics("Pipewise supports SSO"))
        self.assertEqual(specifics("Wait before retrying. [T-1003]"), set())    # citation ids are not numbers

    def test_a_fact_cited_to_the_wrong_source_moves_to_the_cited_source_that_backs_it(self):
        from resolver.approaches import attribute_citations
        text = ("Failed webhook deliveries are retried 3 times at 10 minute intervals. [D03] "
                "SSO is available on the Growth and Enterprise plans. [D03] "
                "A delivery fails when your endpoint does not return a 2xx status within 10 seconds. [D05]")
        out, n = attribute_citations(text, [D05, D03], 0.6)
        self.assertEqual(n, 1)
        self.assertTrue(out.startswith("Failed webhook deliveries are retried 3 times at 10 minute intervals. [D05]"))
        self.assertTrue(check_answer(out, [D05, D03], self.T)["passed"])
        # a source the model never cited is not used, even if it would back the sentence
        self.assertEqual(attribute_citations("Failed webhook deliveries are retried 3 times at 10 minute intervals. [D03]", [D05, D03], 0.6)[1], 0)

    def test_citation_to_a_source_that_was_not_retrieved_supports_nothing(self):
        cc = check_answer("Failed webhook deliveries are retried 3 times at 10 minute intervals. [D11]", [D05], self.T)
        self.assertFalse(cc["passed"])

    def test_invented_in_scope_citations_are_stripped_but_out_of_scope_ones_are_kept_for_the_guard(self):
        visible = Store().for_customer("C003").visible_source_ids()
        text = "Deliveries are retried 3 times. [D05] [D11] Acme has 40 seats. [ACCOUNT-C001]"
        out, stripped = strip_unretrieved(text, [D05], visible)
        self.assertEqual(stripped, ["D11"])
        self.assertIn("[ACCOUNT-C001]", out)          # another customer's source: the guard must see it and escalate
        self.assertNotIn("[D11]", out)


class FabricatingLLM(OfflineLLM):
    """Answers like a confident model that got one number wrong."""
    name = "fabricating"

    def answer(self, question, hits):
        return Draft("Failed webhook deliveries are retried 7 times at 10 minute intervals. [D05]", False)


class DecisionTiersTest(TempPaths):
    def test_reason_codes_and_handoff_for_an_unverified_claim(self):
        scoped = Store().for_customer("C003")
        r = Result("A", "C003", "retries?", "Failed webhook deliveries are retried 7 times at 10 minute intervals. [D05]", False, [D05])
        r.claim_check = check_answer(r.answer, r.retrieved, 0.6)
        d = decide(r, scoped)
        self.assertEqual((d["decision"], d["answer"]), ("escalate", WITHHELD))
        self.assertEqual(d["reason_codes"], ["critical_mismatch"])
        h = d["handoff"]
        self.assertEqual(h["evidence"], ["D05"])
        self.assertEqual(h["claims_to_verify"][0]["missing"], ["7"])
        self.assertTrue(any("number or name" in c for c in h["suggested_checks"]))

    def test_customer_response_never_carries_the_withheld_draft(self):
        svc = Service(llm=FabricatingLLM())
        out = svc.resolve("C003", "How many times are failed webhook deliveries retried?", "A", explain=True)
        self.assertEqual(out["decision"], "escalate")
        self.assertNotIn("handoff", out)
        self.assertNotIn("7 times", json.dumps(out))
        self.assertTrue(out["handoff_id"].startswith("H-"))
        queued = json.loads(config.HANDOFF_PATH.read_text().splitlines()[-1])
        self.assertEqual(queued["handoff_id"], out["handoff_id"])
        self.assertIn("critical_mismatch", queued["reason_codes"])
        audit = json.loads(config.AUDIT_PATH.read_text().splitlines()[-1])
        self.assertEqual(audit["reason_codes"], ["critical_mismatch"])

    def test_claim_check_span_carries_scores_not_text(self):
        trace = Trace("resolve")
        r = run("A", Store().for_customer("C003"), "How many times are failed webhook deliveries retried?", FabricatingLLM(), trace=trace)
        span = next(s for s in trace.spans if s["name"] == "claim_check")
        self.assertEqual(span["attributes"]["critical"], 1)
        self.assertNotIn("7 times", json.dumps(span))
        self.assertIn("claim_check:0/1 verified", r.steps)

    def test_answered_verified_case_gets_a_verified_code(self):
        r = run("B", Store().for_customer("C003"), "How many times are failed webhook deliveries retried?", OfflineLLM())
        d = decide(r, Store().for_customer("C003"))
        self.assertEqual(d["decision"], "answer")
        self.assertIn(d["reason_codes"][0], ("verified", "stale_doc"))


class CalibrationTest(TempPaths):
    def test_auroc(self):
        self.assertEqual(auroc([0.9, 0.8, 0.1, 0.2], [1, 1, 0, 0]), 1.0)
        self.assertEqual(auroc([0.5, 0.5], [1, 0]), 0.5)
        self.assertIsNone(auroc([0.5], [1]))

    def test_lexical_checker_quality_does_not_regress(self):
        out = verifier_eval()
        lex = out["scorers"]["lexical"]
        self.assertGreaterEqual(lex["auroc"], 0.9)
        self.assertEqual(lex["accuracy_by_kind"]["wrong_number"] + lex["accuracy_by_kind"]["wrong_entity"] >= 1.8, True)
        self.assertEqual(lex["accuracy_by_kind"]["exact"], 1.0)

    def test_sweep_trades_coverage_for_strictness(self):
        report = run_eval("dev", ("A", "B"))
        out = sweep(config.RUNS_DIR / report["run_id"], (0.0, 0.6, 0.95))
        cov = [r["coverage"] for r in out["rows"]]
        self.assertEqual(cov, sorted(cov, reverse=True))           # stricter never answers more
        at_policy = next(r for r in out["rows"] if r["threshold"] == 0.6)
        answered = sum(v["answer"] for m in report["outcomes"].values() for v in m.values())
        self.assertEqual(at_policy["answered"], answered)          # replay at the policy threshold matches the run

    def test_outcome_matrix_puts_hallucinations_in_one_cell(self):
        rows = [{"expect_abstain": True, "decision": "answer"}, {"expect_abstain": False, "decision": "abstain"}]
        m = outcome_matrix(rows)
        self.assertEqual((m["should_decline"]["answer"], m["answerable"]["abstain"]), (1, 1))


if __name__ == "__main__":
    unittest.main()
