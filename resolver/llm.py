"""Model seam. Both approaches call only these five methods, so swapping models is one line.

- OfflineLLM: deterministic extractive stand-in. No key, no network. Use it to build and test the
  plumbing, never to report quality numbers.
- OpenAILLM: the real model through the OpenAI SDK (`pip install openai`, set OPENAI_API_KEY and
  OPENAI_MODEL). Select it with RESOLVER_LLM=openai.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field

from .retrieval import Hit
from .text import citations, coverage, sentences, terms

ABSTAIN_TEXT = "I can't answer this from the documentation and resolved tickets available to your account."
CHANGE_MARKERS = re.compile(r"\b(now|no longer|since release|raised|changed|outdated|instead|in addition to|deprecated)\b", re.I)


@dataclass
class Draft:
    text: str
    abstained: bool
    usage: dict = field(default_factory=lambda: {"input_tokens": 0, "output_tokens": 0})


def _answerable_sentences(hit: Hit) -> list[str]:
    """Docs: every sentence. Tickets: only the resolution. Accounts: the profile line."""
    text = hit.chunk.text
    if hit.chunk.kind == "ticket":
        text = text.split("Resolution:", 1)[-1]
    return sentences(text)


class OfflineLLM:
    name = "offline-extractive"
    MIN_OVERLAP = 2

    def answer(self, question: str, hits: list[Hit]) -> Draft:
        q = terms(question)
        scored = []
        for rank, h in enumerate(hits):
            for s in _answerable_sentences(h):
                overlap = len(terms(s) & q)
                scored.append((overlap - rank * 0.01, overlap, s, h.chunk.source_id))
        scored.sort(key=lambda x: -x[0])
        if not scored or scored[0][1] < self.MIN_OVERLAP:
            return Draft(ABSTAIN_TEXT, True)
        best = scored[0][1]
        picked = [x for x in scored if x[1] >= max(self.MIN_OVERLAP, best * 0.5)][:2]
        return Draft(" ".join(f"{s.rstrip('.')}. [{sid}]" for _, _, s, sid in picked), False)

    def grade(self, question: str, hits: list[Hit]) -> list[float]:
        return [round(coverage(question, f"{h.chunk.title} {h.chunk.text}"), 3) for h in hits]

    SYNONYMS = {"sso": "single sign-on saml oidc identity provider", "429": "rate limit too many requests retry-after",
                "login": "sign in session cookie", "email": "mailbox sync", "row": "csv import limit",
                "refund": "billing invoice", "deal": "pipeline stage", "export": "download link"}

    def rewrite(self, question: str, attempt: int) -> str:
        t = terms(question)
        extra = " ".join(v for k, v in self.SYNONYMS.items() if k in t)
        return f"{' '.join(sorted(t))} {extra}".strip() if attempt else f"{question} {extra}".strip()

    def verify(self, text: str, hits: list[Hit]) -> tuple[bool, list[str]]:
        by_source = {}
        for h in hits:
            by_source.setdefault(h.chunk.source_id, []).append(h.chunk.text)
        bad = []
        for s in sentences(text):
            cited = citations(s)
            support = " ".join(t for c in cited for t in by_source.get(c, []))
            if not cited or coverage(s, support) < 0.6:
                bad.append(s)
        return not bad, bad

    def contradicts(self, doc: Hit, ticket: Hit) -> str | None:
        shared = terms(doc.chunk.text) & terms(ticket.chunk.text)
        if len(shared) >= 3 and CHANGE_MARKERS.search(ticket.chunk.text.split("Resolution:", 1)[-1]):
            return f"Newer ticket {ticket.chunk.source_id} ({ticket.chunk.date}) appears to change what {doc.chunk.source_id} (updated {doc.chunk.date}) says."
        return None


class OpenAILLM:
    """Real model. Every call asks for JSON so outputs are machine-checkable."""

    def __init__(self, model: str | None = None):
        from openai import OpenAI  # optional dependency

        self.model = model or os.environ.get("OPENAI_MODEL")
        if not self.model:
            raise RuntimeError("Set OPENAI_MODEL to the chat model your team chose.")
        self.client = OpenAI(timeout=float(os.environ.get("OPENAI_TIMEOUT_S", 60)), max_retries=2)
        self.name = f"openai:{self.model}"
        self.usage = {"input_tokens": 0, "output_tokens": 0}

    def complete_json(self, system: str, user: dict) -> dict:
        r = self.client.chat.completions.create(
            model=self.model, response_format={"type": "json_object"},
            messages=[{"role": "system", "content": system}, {"role": "user", "content": json.dumps(user)}])
        if r.usage:
            self.usage["input_tokens"] += r.usage.prompt_tokens
            self.usage["output_tokens"] += r.usage.completion_tokens
        return json.loads(r.choices[0].message.content)

    @staticmethod
    def _passages(hits: list[Hit]) -> list[dict]:
        return [{"source_id": h.chunk.source_id, "kind": h.chunk.kind, "date": h.chunk.date, "title": h.chunk.title, "text": h.chunk.text} for h in hits]

    def answer(self, question: str, hits: list[Hit]) -> Draft:
        from .prompts import ANSWER_SYSTEM
        before = dict(self.usage)
        out = self.complete_json(ANSWER_SYSTEM, {"question": question, "passages": self._passages(hits)})
        usage = {k: self.usage[k] - before[k] for k in self.usage}
        if out.get("abstain"):
            return Draft(ABSTAIN_TEXT, True, usage)
        return Draft(str(out.get("answer", "")), False, usage)

    def grade(self, question: str, hits: list[Hit]) -> list[float]:
        from .prompts import GRADE_SYSTEM
        out = self.complete_json(GRADE_SYSTEM, {"question": question, "passages": self._passages(hits)})
        scores = out.get("scores", [])
        return [float(scores[i]) if i < len(scores) else 0.0 for i in range(len(hits))]

    def rewrite(self, question: str, attempt: int) -> str:
        from .prompts import REWRITE_SYSTEM
        return str(self.complete_json(REWRITE_SYSTEM, {"question": question, "attempt": attempt}).get("query", question))

    def verify(self, text: str, hits: list[Hit]) -> tuple[bool, list[str]]:
        from .prompts import VERIFY_SYSTEM
        out = self.complete_json(VERIFY_SYSTEM, {"answer": text, "passages": self._passages(hits)})
        bad = [str(s) for s in out.get("unsupported", [])]
        return bool(out.get("supported")) and not bad, bad

    def contradicts(self, doc: Hit, ticket: Hit) -> str | None:
        from .prompts import CONTRADICT_SYSTEM
        out = self.complete_json(CONTRADICT_SYSTEM, {"doc": self._passages([doc])[0], "newer_ticket": self._passages([ticket])[0]})
        return str(out.get("note") or "contradiction") if out.get("contradicts") else None


def get_llm(name: str | None = None):
    name = name or os.environ.get("RESOLVER_LLM", "offline")
    return OpenAILLM() if name == "openai" else OfflineLLM()
