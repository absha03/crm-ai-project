import unittest

from resolver.approaches import Result, attribute_citations, run
from resolver.decision import WITHHELD, decide
from resolver.llm import OfflineLLM
from resolver.retrieval import Hit
from resolver.store import Chunk, Store
from resolver.tracing import Trace


class PipelineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.store, cls.llm = Store(), OfflineLLM()

    def ask(self, approach, customer, question, hidden=()):
        scoped = self.store.for_customer(customer, hidden)
        r = run(approach, scoped, question, self.llm)
        return r, decide(r, scoped)

    def test_b_flags_stale_doc_and_answers_from_newer_ticket(self):
        r, d = self.ask("B", "C002", "What is the maximum number of rows allowed in a CSV import file?")
        self.assertEqual([(f["doc"], f["ticket"]) for f in r.stale_flags], [("D02", "T-1007")])
        self.assertIn("50,000", r.answer)
        self.assertNotIn("10,000 rows per file", r.answer)
        self.assertEqual((d["decision"], d["risk"]), ("answer", "Medium"))

    def test_a_does_not_flag_stale_docs(self):
        r, _ = self.ask("A", "C002", "What is the maximum number of rows allowed in a CSV import file?")
        self.assertEqual(r.stale_flags, [])

    def test_hidden_ticket_resolution_finds_earlier_fix(self):
        r, d = self.ask("B", "C002", "Emails from our Outlook mailbox stopped syncing after IT rotated passwords. How do we fix it?", ("T-1014",))
        self.assertIn("T-1001", d["citations"])
        self.assertNotIn("T-1014", [h.chunk.source_id for h in r.retrieved])

    def test_b_abstains_without_evidence(self):
        r, d = self.ask("B", "C003", "Does the iPhone app work offline?")
        self.assertTrue(r.abstained)
        self.assertEqual(d["decision"], "abstain")

    def test_guard_withholds_out_of_scope_citation(self):
        scoped = self.store.for_customer("C002")
        fake = Result("A", "C002", "seats?", "Seats increased from 250 to 300. [T-1010]", False, [])
        d = decide(fake, scoped)
        self.assertEqual((d["decision"], d["answer"]), ("escalate", WITHHELD))

    def test_guard_withholds_foreign_email(self):
        scoped = self.store.for_customer("C002")
        fake = Result("A", "C002", "who?", "Contact ops@acme.example for help. [D01]", False, [])
        self.assertEqual(decide(fake, scoped)["decision"], "escalate")

    def test_uncited_sentence_escalates(self):
        scoped = self.store.for_customer("C001")
        fake = Result("A", "C001", "sync?", "Email sync runs every 15 minutes. [D01] It also syncs calendars.", False, [])
        self.assertEqual(decide(fake, scoped)["decision"], "escalate")


def _hit(source_id, text, title="Export ticket"):
    return Hit(Chunk(f"{source_id}#0", source_id, "ticket", title, text, "2026-06-02", "all"), 1.0)


class CitationAttributionTest(unittest.TestCase):
    """Real models group citations at the end; attribution may only reuse sources the model cited and that support the sentence."""
    T = _hit("T-1006", "Export download links are valid for 24 hours. Start a new export under Settings > Data > Export. "
                       "Large exports can take up to 2 hours to arrive.")
    MIN = 0.6

    def test_grouped_citation_is_attributed_and_answer_passes_the_guard(self):
        text = ("Export links are valid for 24 hours, so start a new export under Settings > Data > Export. "
                "Large exports can take up to 2 hours. [T-1006]")
        out, n = attribute_citations(text, [self.T], self.MIN)
        self.assertEqual(n, 1)
        self.assertTrue(out.startswith("Export links are valid for 24 hours, so start a new export under Settings > Data > Export. [T-1006]"))
        scoped = Store().for_customer("C003")
        self.assertEqual(decide(Result("A", "C003", "export?", out, False, [self.T]), scoped)["decision"], "answer")

    def test_unsupported_sentence_stays_uncited_and_is_withheld(self):
        text = "Exports are emailed as encrypted ZIP archives to the account owner. Links last 24 hours. [T-1006]"
        out, n = attribute_citations(text, [self.T], self.MIN)
        self.assertEqual((out, n), (text, 0))
        scoped = Store().for_customer("C003")
        self.assertEqual(decide(Result("A", "C003", "export?", out, False, [self.T]), scoped)["decision"], "escalate")

    def test_a_wrong_number_is_never_attributed(self):
        text = "Export download links are valid for 48 hours. Start a new export under Settings > Data > Export. [T-1006]"
        self.assertEqual(attribute_citations(text, [self.T], self.MIN)[1], 0)

    def test_only_sources_the_model_cited_and_retrieved_are_used(self):
        other = _hit("D06", "Export download links are valid for 24 hours.", "Data export")
        text = "Export download links are valid for 24 hours. Start a new export. [D06]"
        # T-1006 covers the first sentence but the model never cited it; D06 was cited but not retrieved
        self.assertEqual(attribute_citations(text, [self.T], self.MIN)[1], 0)
        self.assertEqual(attribute_citations(text, [self.T, other], self.MIN), (
            "Export download links are valid for 24 hours. [D06] Start a new export. [D06]", 1))

    def test_run_keeps_the_model_text_and_traces_the_step(self):
        store, trace = Store(), Trace("resolve")
        r = run("A", store.for_customer("C003"), "The data export link in my email says it expired. How do I get my export?",
                OfflineLLM(), trace=trace)
        self.assertEqual(r.model_answer, r.answer)          # the offline model cites every sentence: a no-op
        span = next(s for s in trace.spans if s["name"] == "attribute")
        self.assertEqual((span["attributes"]["attributed"], span["attributes"]["uncited_left"]), (0, 0))


if __name__ == "__main__":
    unittest.main()
