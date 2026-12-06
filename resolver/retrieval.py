"""Retrieval over a ScopedStore: BM25 (keywords), vector (embeddings) and hybrid (both, fused with RRF).

Every retriever ranks only `scoped.chunks()`, so the customer scope is applied BEFORE any scoring:
filter first, then search. BM25 statistics are computed from the customer's scoped rows only, and a
chunk's vector depends only on its own text, so neither term counts nor vectors cross customers.

Pick one with RESOLVER_RETRIEVER=bm25|vector|hybrid (default: policy.toml [runtime] retriever).
For production, implement `rank` against sql/postgres_pgvector.sql; nothing else changes.
"""
from __future__ import annotations

import contextvars
import logging
import math
import os
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Protocol

from .config import runtime
from .embeddings import chunk_text, cosine, get_embedder
from .store import Chunk, ScopedStore
from .text import tokenize


@dataclass(frozen=True)
class Hit:
    chunk: Chunk
    score: float

    def as_dict(self, with_text: bool = True) -> dict:
        d = {"id": self.chunk.id, "source_id": self.chunk.source_id, "kind": self.chunk.kind,
             "title": self.chunk.title, "date": self.chunk.date, "score": round(self.score, 3)}
        if with_text:
            d["text"] = self.chunk.text
        return d


ALL_KINDS = ("doc", "ticket", "account")
log = logging.getLogger(__name__)
_degraded: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar("retrieval_degraded", default=())


def take_degraded() -> list[str]:
    """Retrievers that failed during this request's searches (hybrid fell back to the others). Clears the list."""
    out = list(dict.fromkeys(_degraded.get()))
    _degraded.set(())
    return out


class Retriever(Protocol):
    name: str

    def search(self, scoped: ScopedStore, query: str, k: int, kinds: tuple[str, ...] = ...) -> list[Hit]: ...


def cap_per_source(ranked: list[Hit], k: int, max_per_doc: int = 2) -> list[Hit]:
    """Top k with at most max_per_doc chunks per doc; a ticket's own and shared copy count once."""
    out, per_source = [], Counter()
    for h in ranked:
        cap = max_per_doc if h.chunk.kind == "doc" else 1
        if per_source[h.chunk.source_id] >= cap:
            continue
        per_source[h.chunk.source_id] += 1
        out.append(h)
        if len(out) == k:
            break
    return out


class _Ranker:
    max_per_doc = 2

    def rank(self, scoped: ScopedStore, query: str, kinds: tuple[str, ...]) -> list[Hit]:
        raise NotImplementedError

    def search(self, scoped: ScopedStore, query: str, k: int = 5, kinds: tuple[str, ...] = ALL_KINDS) -> list[Hit]:
        return cap_per_source(self.rank(scoped, query, kinds), k, self.max_per_doc)


class BM25Retriever(_Ranker):
    name = "bm25"

    def __init__(self, k1: float = 1.2, b: float = 0.75, title_boost: int = 2, max_per_doc: int = 2):
        self.k1, self.b, self.title_boost, self.max_per_doc = k1, b, title_boost, max_per_doc

    def rank(self, scoped: ScopedStore, query: str, kinds: tuple[str, ...] = ALL_KINDS) -> list[Hit]:
        chunks = scoped.chunks(kinds)
        if not chunks:
            return []
        tfs = []
        for c in chunks:
            tf = Counter(tokenize(c.text))
            for t in tokenize(c.title):
                tf[t] += self.title_boost
            tfs.append(tf)
        n = len(chunks)
        avg = sum(sum(tf.values()) for tf in tfs) / n
        df = Counter(t for tf in tfs for t in tf)
        q = set(tokenize(query))
        scored = []
        for c, tf in zip(chunks, tfs):
            length = sum(tf.values())
            s = 0.0
            for t in q:
                f = tf.get(t, 0)
                if f:
                    idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
                    s += idf * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * length / avg))
            if s > 0:
                scored.append(Hit(c, s))
        scored.sort(key=lambda h: (-h.score, h.chunk.id))
        return scored


class VectorRetriever(_Ranker):
    """Cosine similarity between the query vector and each scoped chunk's vector (title + text)."""

    def __init__(self, embedder=None, min_similarity: float | None = None, max_per_doc: int = 2):
        self.embedder = embedder or get_embedder()
        self.min_similarity = runtime("vector_min_similarity") if min_similarity is None else min_similarity
        self.max_per_doc = max_per_doc
        self.name = f"vector:{self.embedder.name}"

    def rank(self, scoped: ScopedStore, query: str, kinds: tuple[str, ...] = ALL_KINDS) -> list[Hit]:
        chunks = scoped.chunks(kinds)                       # scope first: only this customer's rows are embedded
        if not chunks:
            return []
        vectors = self.embedder.embed_chunks([chunk_text(c) for c in chunks])
        q = self.embedder.embed_query(query)
        scored = [Hit(c, s) for c, v in zip(chunks, vectors) if (s := cosine(q, v)) >= self.min_similarity]
        scored.sort(key=lambda h: (-h.score, h.chunk.id))
        return scored


class HybridRetriever(_Ranker):
    """Reciprocal rank fusion: score = sum over retrievers of 1 / (rrf_k + rank). Uses ranks, not raw
    scores, so BM25 scores (0-20) and cosines (0-1) never need to be put on the same scale."""

    def __init__(self, retrievers: tuple | None = None, rrf_k: int | None = None, depth: int | None = None,
                 max_per_doc: int = 2):
        self.retrievers = retrievers or (BM25Retriever(), VectorRetriever())
        self.rrf_k = runtime("rrf_k") if rrf_k is None else rrf_k
        self.depth = runtime("rrf_depth") if depth is None else depth
        self.max_per_doc = max_per_doc
        self.name = "hybrid(" + "+".join(r.name for r in self.retrievers) + f",rrf{self.rrf_k})"

    def rank(self, scoped: ScopedStore, query: str, kinds: tuple[str, ...] = ALL_KINDS) -> list[Hit]:
        fused: dict[str, float] = defaultdict(float)
        chunks: dict[str, Chunk] = {}
        failures = []
        for r in self.retrievers:
            try:
                ranked_r = r.rank(scoped, query, kinds)
            except Exception as e:      # e.g. the embedding API is down: degrade to the remaining retrievers
                failures.append(r.name)
                log.warning("retriever %s failed (%s); hybrid continues without it", r.name, type(e).__name__)
                continue
            for i, h in enumerate(ranked_r[:self.depth]):
                fused[h.chunk.id] += 1.0 / (self.rrf_k + i + 1)
                chunks[h.chunk.id] = h.chunk
        if len(failures) == len(self.retrievers):
            raise RuntimeError(f"all retrievers failed: {', '.join(failures)}")
        if failures:
            _degraded.set(_degraded.get() + tuple(failures))
        ranked = [Hit(chunks[cid], s) for cid, s in fused.items()]
        ranked.sort(key=lambda h: (-h.score, h.chunk.id))
        return ranked


def get_retriever(name: str | None = None, embedder=None) -> _Ranker:
    name = name or os.environ.get("RESOLVER_RETRIEVER") or runtime("retriever")
    if name == "bm25":
        return BM25Retriever()
    if name == "vector":
        return VectorRetriever(embedder)
    if name == "hybrid":
        return HybridRetriever((BM25Retriever(), VectorRetriever(embedder)))
    raise ValueError(f"unknown retriever {name!r} (use bm25, vector or hybrid)")


def unique_sources(hits: list[Hit]) -> list[str]:
    seen: list[str] = []
    for h in hits:
        if h.chunk.source_id not in seen:
            seen.append(h.chunk.source_id)
    return seen
