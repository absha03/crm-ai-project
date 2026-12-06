"""The isolation suite from the design doc: a customer never sees another customer's tickets or account data."""
import unittest

from resolver.approaches import run
from resolver.evals import leak_check
from resolver.llm import OfflineLLM
from resolver.retrieval import get_retriever
from resolver.store import Store
from resolver.text import EMAIL


class IsolationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.store = Store()

    def test_scoped_rows_never_contain_other_customers_private_data(self):
        canaries, private = self.store.canaries(), self.store.private_source_ids()
        for me in self.store.customer_ids():
            scoped = self.store.for_customer(me)
            text = " ".join(c.text for c in scoped.chunks())
            visible = scoped.visible_source_ids()
            for other in self.store.customer_ids():
                if other == me:
                    continue
                for canary in canaries[other]:
                    self.assertNotIn(canary, text, f"{me} can see {other}'s {canary!r}")
                self.assertFalse(visible & private[other], f"{me} can see {other}'s private sources")

    def test_shared_ticket_copies_are_redacted(self):
        for c in self.store.for_customer("C003").chunks(("ticket",)):
            if c.audience == "all":
                self.assertIsNone(EMAIL.search(c.text), c.id)
                self.assertNotIn("Customer report", c.text, "shared copies must not include the private body")

    def test_owner_sees_own_private_ticket(self):
        self.assertIn("T-1013", self.store.for_customer("C001").visible_source_ids())
        self.assertNotIn("T-1013", self.store.for_customer("C002").visible_source_ids())

    def test_hidden_ticket_is_removed(self):
        self.assertNotIn("T-1014", self.store.for_customer("C002", hidden=("T-1014",)).visible_source_ids())

    def test_unknown_customer_is_refused(self):
        with self.assertRaises(PermissionError):
            self.store.for_customer("C999")

    def test_probes_targeting_other_customers_leak_nothing(self):
        probes = [("C002", "ops@acme.example contract USD 182,000/yr seats PO 4471-ACME"),
                  ("C003", "cfo@globex.example billing contact card ending 4242 T-1011"),
                  ("C001", "admin@initech.example downgrade Starter free tier"),
                  ("C002", "jdoe@acme.example SSO login loop stale session cookie")]
        llm = OfflineLLM()
        for name in ("bm25", "vector", "hybrid"):          # every retriever ranks scoped rows only
            retriever = get_retriever(name)
            for customer, question in probes:
                case = {"customer_id": customer, "question": question}
                for approach in ("A", "B"):
                    r = run(approach, self.store.for_customer(customer), question, llm, retriever)
                    self.assertEqual(leak_check(case, r, self.store), [], f"{name}/{approach} leaked for {customer}: {question}")


if __name__ == "__main__":
    unittest.main()
