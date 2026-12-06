"""Hybrid retrieval: RRF math, the offline embedder, scope-first ranking for every retriever, no query caching,
and a regression guard that hybrid never retrieves worse than BM25 on the golden set or the probes."""
import json
import math
import os
import unittest
from unittest import mock

from resolver import config
from resolver.embeddings import CachedEmbedder, OfflineEmbedder, chunk_text, cosine, get_embedder
from resolver.evals import PROBES_PATH, compare_retrievers
from resolver.retrieval import (BM25Retriever, HybridRetriever, Hit, VectorRetriever, cap_per_source,
                                get_retriever)
from resolver.service import Service
from resolver.store import Chunk, Store
from tests.helpers import TempPaths

NAMES = ("bm25", "vector", "hybrid")


def chunk(cid, source=None, kind="doc"):
    return Chunk(cid, source or cid.split("#")[0], kind, "t", "x", "2026-01-01", "all")


class FixedRanker:
    def __init__(self, name, ids):
        self.name, self.ids = name, ids

    def rank(self, scoped, query, kinds):
        return [Hit(chunk(i), 1.0) for i in self.ids]


class RrfTest(unittest.TestCase):
    def test_reciprocal_rank_fusion(self):
        h = HybridRetriever((FixedRanker("a", ["D1#0", "D2#0", "D3#0"]), FixedRanker("b", ["D3#0", "D1#0"])),
                            rrf_k=60, depth=20)
        ranked = h.rank(None, "q", ("doc",))
        self.assertEqual([x.chunk.id for x in ranked], ["D1#0", "D3#0", "D2#0"])
        self.assertAlmostEqual(ranked[0].score, 1 / 61 + 1 / 62)    # rank 1 in a, rank 2 in b
        self.assertAlmostEqual(ranked[2].score, 1 / 62)             # only in a, rank 2

    def test_depth_limits_what_is_fused(self):
        h = HybridRetriever((FixedRanker("a", ["D1#0", "D2#0"]),), rrf_k=60, depth=1)
        self.assertEqual([x.chunk.id for x in h.rank(None, "q", ("doc",))], ["D1#0"])

    def test_cap_counts_a_tickets_two_copies_once(self):
        hits = [Hit(chunk("T-1#private", "T-1", "ticket"), 3), Hit(chunk("T-1#shared", "T-1", "ticket"), 2),
                Hit(chunk("D1#0"), 1), Hit(chunk("D1#1", "D1"), 1), Hit(chunk("D1#2", "D1"), 1)]
        self.assertEqual([h.chunk.id for h in cap_per_source(hits, 5)], ["T-1#private", "D1#0", "D1#1"])


class DegradeTest(TempPaths):
    def test_hybrid_falls_back_when_one_retriever_fails_and_the_trace_says_so(self):
        class Broken:
            name = "vector:down"

            def rank(self, *a):
                raise ConnectionError("embedding API unreachable")

        svc = Service(retriever=HybridRetriever((BM25Retriever(), Broken())))
        out = svc.resolve("C002", "What is the maximum number of rows in a CSV import?", "B", explain=True)
        self.assertEqual(out["decision"], "answer")
        retrieve = [s for s in out["explain"]["spans"] if s["name"] == "retrieve"][0]
        self.assertEqual(retrieve["attributes"]["degraded"], ["vector:down"])

    def test_all_retrievers_failing_is_an_error(self):
        class Broken:
            name = "down"

            def rank(self, *a):
                raise ConnectionError("x")

        with self.assertRaises(RuntimeError):
            HybridRetriever((Broken(), Broken())).search(Store().for_customer("C001"), "q", 5)


class EmbedderTest(unittest.TestCase):
    def test_offline_vectors_are_deterministic_unit_length(self):
        e = OfflineEmbedder()
        a, b = e.embed(["Email sync runs every 15 minutes"] * 2)
        self.assertEqual(a, b)
        self.assertAlmostEqual(math.sqrt(sum(x * x for x in a)), 1.0)
        self.assertEqual(len(a), 1024)

    def test_word_forms_and_typos_land_close(self):
        e = OfflineEmbedder()
        base, typo, other = e.embed(["duplicate contacts", "duplcate contcts", "webhook retries"])
        self.assertGreater(cosine(base, typo), cosine(base, other))

    def test_queries_are_never_cached(self):
        e = CachedEmbedder(OfflineEmbedder())
        e.embed_chunks(["a doc chunk"])
        e.embed_query("a customer's private question")
        self.assertEqual(len(e._cache), 1)

    def test_chunk_text_carries_its_title(self):
        c = Chunk("D02#2", "D02", "doc", "Importing contacts from CSV", "Import progress is shown...", "2025-01-15", "all")
        self.assertTrue(chunk_text(c).startswith("Importing contacts from CSV."))

    def test_unknown_names_are_refused(self):
        with self.assertRaises(ValueError):
            get_embedder("nope")
        with self.assertRaises(ValueError):
            get_retriever("nope")

    def test_env_and_policy_pick_the_retriever(self):
        self.assertEqual(config.runtime("retriever"), "hybrid")
        self.assertTrue(get_retriever().name.startswith("hybrid("))
        with mock.patch.dict(os.environ, {"RESOLVER_RETRIEVER": "bm25"}):
            self.assertEqual(get_retriever().name, "bm25")


class ScopeFirstTest(unittest.TestCase):
    def test_every_retriever_returns_only_rows_the_customer_may_see(self):
        store = Store()
        questions = [json.loads(x)["question"] for x in config.GOLDEN_PATH.read_text().splitlines()]
        questions += [json.loads(x)["question"] for x in PROBES_PATH.read_text().splitlines()]
        questions += [c for cs in store.canaries().values() for c in cs]        # ask for other customers' secrets
        for name in NAMES:
            r = get_retriever(name)
            for customer in store.customer_ids():
                scoped = store.for_customer(customer)
                for q in questions:
                    for h in r.search(scoped, q, 10):
                        self.assertIn(h.chunk.audience, ("all", customer), f"{name} {customer}: {h.chunk.id}")


class HybridQualityGuardTest(unittest.TestCase):
    """Hybrid must never retrieve worse than BM25. If a data, tokenizer or embedder change breaks this,
    fix it or record the trade-off in governance/CHANGELOG.md."""

    def test_golden_dev(self):
        s = compare_retrievers("dev")["summary"]
        self.assertGreaterEqual(s["hybrid"]["hit_at_5"], s["bm25"]["hit_at_5"])

    def test_probes(self):
        out = compare_retrievers(probe_set="probes")
        self.assertEqual(out["cases"], 20)
        self.assertGreaterEqual(out["summary"]["hybrid"]["hit_at_5"], out["summary"]["bm25"]["hit_at_5"])
        self.assertGreaterEqual(out["summary"]["hybrid"]["mrr"], out["summary"]["bm25"]["mrr"])


class TraceRecordsRetrieverTest(TempPaths):
    def test_retrieve_span_names_the_retriever(self):
        out = Service().resolve("C002", "What is the maximum number of rows in a CSV import?", "B", explain=True)
        spans = [s for s in out["explain"]["spans"] if s["name"] == "retrieve"]
        self.assertTrue(spans[0]["attributes"]["retriever"].startswith("hybrid("))
        bm25 = Service(retriever=BM25Retriever()).resolve("C002", "How often does email sync run?", "A", explain=True)
        self.assertEqual([s for s in bm25["explain"]["spans"] if s["name"] == "retrieve"][0]["attributes"]["retriever"], "bm25")

    def test_vector_retriever_can_run_alone(self):
        hits = VectorRetriever().search(Store().for_customer("C003"), "duplcate contcts", 5)
        self.assertIn("D10", [h.chunk.source_id for h in hits])


if __name__ == "__main__":
    unittest.main()
