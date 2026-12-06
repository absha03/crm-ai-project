"""Embedding seam: text -> unit-length vector. Same idea as the model seam in llm.py.

- OfflineEmbedder (default) needs no key and is deterministic. It hashes word stems and character
  trigrams into a fixed-size vector, so it catches partial word overlap ("syncing" ~ "sync",
  "Outlook" ~ "outlook.com") but it does NOT understand meaning ("spreadsheet" is not near "CSV").
  Treat it as a stand-in that exercises the vector path, not as a semantic model.
- OpenAIEmbedder (RESOLVER_EMBEDDER=openai) calls text-embedding-3-small (1536 dimensions, matching
  sql/postgres_pgvector.sql). Not run here: no key was used.

Isolation: a chunk's vector depends only on that chunk's own text (no corpus statistics), so a vector
carries nothing from another customer. Vectors are cached by a hash of model + text, and only looked up
for chunks the ScopedStore returned, so the cache never hands one customer another customer's rows.
"""
from __future__ import annotations

import hashlib
import math
import os
import re

from .text import tokenize


def _unit(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v))
    return [x / n for x in v] if n else v


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))       # inputs are unit length


class OfflineEmbedder:
    WORD_WEIGHT, TRIGRAM_WEIGHT = 1.0, 0.35

    def __init__(self, dim: int = 1024):
        self.dim = dim
        self.name = f"offline-hash-{dim}"

    def _slot(self, feature: str) -> tuple[int, float]:
        h = hashlib.blake2b(feature.encode(), digest_size=8).digest()   # stable across runs, unlike hash()
        return int.from_bytes(h[:4], "big") % self.dim, (1.0 if h[4] & 1 else -1.0)

    def _one(self, text: str) -> list[float]:
        v = [0.0] * self.dim
        for w in tokenize(text):
            i, sign = self._slot("w:" + w)
            v[i] += sign * self.WORD_WEIGHT
        for raw in re.findall(r"[a-z0-9]{3,}", text.lower()):
            padded = f"#{raw}#"
            for j in range(len(padded) - 2):
                i, sign = self._slot("c:" + padded[j:j + 3])
                v[i] += sign * self.TRIGRAM_WEIGHT
        return _unit(v)

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._one(t) for t in texts]


class OpenAIEmbedder:
    BATCH = 96

    def __init__(self, model: str | None = None):
        from openai import OpenAI          # pip install -e ".[openai]"
        self.client = OpenAI()
        self.model = model or os.environ.get("OPENAI_EMBED_MODEL", "text-embedding-3-small")
        self.name = f"openai:{self.model}"

    def embed(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), self.BATCH):
            r = self.client.embeddings.create(model=self.model, input=texts[i:i + self.BATCH])
            out += [_unit(list(d.embedding)) for d in sorted(r.data, key=lambda d: d.index)]
        return out


class CachedEmbedder:
    """Embeds each distinct chunk text once. Queries are never cached (they may be customer text)."""

    def __init__(self, inner):
        self.inner, self.name, self._cache = inner, inner.name, {}

    def _key(self, text: str) -> str:
        return hashlib.sha256(f"{self.name}\n{text}".encode()).hexdigest()

    def embed_chunks(self, texts: list[str]) -> list[list[float]]:
        missing = [t for t in dict.fromkeys(texts) if self._key(t) not in self._cache]
        for t, v in zip(missing, self.inner.embed(missing) if missing else []):
            self._cache[self._key(t)] = v
        return [self._cache[self._key(t)] for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self.inner.embed([text])[0]


def chunk_text(chunk) -> str:
    """What gets embedded: a contextual header (the title) plus the chunk, so 'Import progress is shown...'
    still carries 'Importing contacts from CSV'."""
    return f"{chunk.title}. {chunk.text}"


def get_embedder(name: str | None = None) -> CachedEmbedder:
    name = name or os.environ.get("RESOLVER_EMBEDDER", "offline")
    if name not in ("offline", "openai"):
        raise ValueError(f"unknown embedder {name!r} (use offline or openai)")
    return CachedEmbedder(OpenAIEmbedder() if name == "openai" else OfflineEmbedder())
