"""Approach A (vanilla RAG) and approach B (corrective RAG). Same store, same retriever, same model seam.

B is written as explicit node functions over a state dict with hard caps, so it maps one-to-one onto a
LangGraph StateGraph (retrieve -> grade -> [rewrite -> retrieve] -> stale_check -> draft -> verify) if the
team wants LangGraph's tracing and checkpointing later.
"""
from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field

from .claims import check_answer, specifics, strip_unretrieved
from .config import runtime
from .llm import ABSTAIN_TEXT
from .retrieval import Hit, Retriever, get_retriever, take_degraded, unique_sources
from .store import ScopedStore
from .text import CITATION, citations, coverage, sentences, terms
from .tracing import Trace


@dataclass
class Result:
    approach: str
    customer_id: str
    question: str
    answer: str
    abstained: bool
    retrieved: list[Hit]
    stale_flags: list[dict] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)
    verified: bool | None = None
    model_answer: str = ""          # the model's text before citation attribution (kept for audit and evals)
    claim_check: dict | None = None # claims.check_answer on the final text (None when abstained)
    stripped_citations: list[str] = field(default_factory=list)
    usage: dict = field(default_factory=lambda: {"input_tokens": 0, "output_tokens": 0})
    latency_ms: float = 0.0
    trace_id: str = ""

    @property
    def citations(self) -> list[str]:
        return citations(self.answer)

    def as_dict(self, with_text: bool = False) -> dict:
        return {"approach": self.approach, "customer_id": self.customer_id, "question": self.question,
                "answer": self.answer, "abstained": self.abstained, "citations": self.citations,
                "retrieved": [h.as_dict(with_text) for h in self.retrieved], "stale_flags": self.stale_flags,
                "steps": self.steps, "verified": self.verified, "claim_check": self.claim_check, "usage": self.usage,
                "latency_ms": round(self.latency_ms, 1), "trace_id": self.trace_id}


def _add_usage(total: dict, part: dict) -> None:
    for k in total:
        total[k] += part.get(k, 0)


def run_a(scoped: ScopedStore, question: str, llm, retriever: Retriever, trace: Trace) -> Result:
    """Top-k scoped search, one model call with a cite-or-abstain prompt."""
    t0 = time.perf_counter()
    with trace.span("retrieve", k=runtime("retrieval_k"), retriever=retriever.name) as s:
        hits = retriever.search(scoped, question, runtime("retrieval_k"))
        s["sources"] = unique_sources(hits)
        if degraded := take_degraded():
            s["degraded"] = degraded
    with trace.span("generate", model=llm.name) as s:
        draft = llm.answer(question, hits) if hits else None
        s["abstained"] = draft is None or draft.abstained
    r = Result("A", scoped.customer_id, question, draft.text if draft else ABSTAIN_TEXT,
               draft is None or draft.abstained, hits, steps=["retrieve", "generate"], trace_id=trace.trace_id)
    if draft:
        _add_usage(r.usage, draft.usage)
    r.latency_ms = (time.perf_counter() - t0) * 1000
    return r


def detect_stale(hits: list[Hit], llm) -> list[dict]:
    """Pair each retrieved doc chunk with each newer retrieved ticket and ask whether the ticket changes it."""
    flags = []
    docs = [h for h in hits if h.chunk.kind == "doc"]
    tickets = [h for h in hits if h.chunk.kind == "ticket"]
    for d in docs:
        for t in tickets:
            if t.chunk.date > d.chunk.date:
                note = llm.contradicts(d, t)
                if note:
                    flags.append({"doc": d.chunk.source_id, "doc_chunk": d.chunk.id, "doc_date": d.chunk.date,
                                  "ticket": t.chunk.source_id, "ticket_date": t.chunk.date, "note": note})
    return flags


def run_b(scoped: ScopedStore, question: str, llm, retriever: Retriever, trace: Trace) -> Result:
    """Corrective loop: retrieve with two scoped tools, grade, rewrite if weak, flag stale docs, draft, verify."""
    t0 = time.perf_counter()
    state = {"query": question, "relevant": [], "pool": [], "steps": []}
    threshold, max_retries = runtime("grade_threshold"), runtime("max_retries")

    for attempt in range(max_retries + 1):
        # Never put query text in a span: attempt 0 is the customer's own question (policy [data]).
        with trace.span("retrieve", attempt=attempt, rewritten=attempt > 0, retriever=retriever.name,
                        query_sha256=hashlib.sha256(state["query"].encode()).hexdigest()[:16]) as s:
            docs = retriever.search(scoped, state["query"], 4, kinds=("doc",))               # tool: doc_search
            tickets = retriever.search(scoped, state["query"], 4, kinds=("ticket", "account"))  # tool: ticket_search
            pool = sorted(docs + tickets, key=lambda h: -h.score)
            s["sources"] = unique_sources(pool)
            if degraded := take_degraded():
                s["degraded"] = degraded
        with trace.span("grade", attempt=attempt) as s:
            scores = llm.grade(question, pool) if pool else []
            relevant = [h for h, g in zip(pool, scores) if g >= threshold]
            s["relevant"] = [h.chunk.source_id for h in relevant]
        state["pool"], state["relevant"] = pool, relevant
        state["steps"].append(f"retrieve#{attempt}:{len(pool)} graded_relevant:{len(relevant)}")
        if relevant:
            break
        if attempt < max_retries:
            with trace.span("rewrite", attempt=attempt):
                state["query"] = llm.rewrite(question, attempt)
            state["steps"].append("rewrite")

    result = Result("B", scoped.customer_id, question, ABSTAIN_TEXT, True, state["pool"],
                    steps=state["steps"], trace_id=trace.trace_id)
    if not state["relevant"]:
        result.steps.append("abstain:no_relevant_evidence")
        result.latency_ms = (time.perf_counter() - t0) * 1000
        return result

    with trace.span("stale_check") as s:
        result.stale_flags = detect_stale(state["relevant"], llm)
        s["flags"] = len(result.stale_flags)
    superseded = {f["doc_chunk"] for f in result.stale_flags}
    evidence = [h for h in state["relevant"] if h.chunk.id not in superseded]   # answer from the newer ticket

    with trace.span("draft", model=llm.name):
        draft = llm.answer(question, evidence)
    _add_usage(result.usage, draft.usage)
    result.steps.append("draft")
    if draft.abstained:
        result.steps.append("abstain:model_declined")
        result.latency_ms = (time.perf_counter() - t0) * 1000
        return result

    text = draft.text
    for round_ in range(runtime("max_verify_rounds") + 1):
        with trace.span("verify", round=round_) as s:
            ok, bad = llm.verify(text, evidence)
            s["unsupported"] = len(bad)
        result.steps.append(f"verify#{round_}:{'ok' if ok else f'{len(bad)} unsupported'}")
        if ok:
            break
        text = " ".join(s for s in sentences(text) if s not in bad)   # drop unsupported claims, then re-check
        if not text:
            break
    result.verified = ok
    if ok and text:
        result.answer, result.abstained = text, False
    else:
        result.steps.append("abstain:verification_failed")
    result.latency_ms = (time.perf_counter() - t0) * 1000
    return result


def attribute_citations(text: str, hits: list[Hit], min_coverage: float) -> tuple[str, int]:
    """Give an uncited sentence a citation, but only from a source the model already cited in this answer,
    only if that source was retrieved in the customer's scope, only if it covers at least `min_coverage`
    of the sentence's content terms, and only if every number in the sentence appears in that source.

    Real models often write "Sentence one. Sentence two. [T-1006]": correct, but the guard withholds
    sentence one. They also sometimes put a fact next to the wrong one of the sources they cited; the same
    rule then moves the citation to the cited source that backs it. This adds no new sources and no new
    claims; a sentence no cited source supports keeps its text and citations and the answer is still
    withheld. "Every number" includes specific names (claims.specifics). Returns the new text and the count.
    """
    cited = citations(text)
    support = {sid: " ".join(f"{h.chunk.title}. {h.chunk.text}" for h in hits if h.chunk.source_id == sid)
               for sid in cited}
    support = {sid: t for sid, t in support.items() if t}

    def backs(s: str, sid: str) -> bool:
        return coverage(s, support[sid]) >= min_coverage and specifics(s) <= terms(support[sid])

    out, attached = [], 0
    for s in sentences(text):
        own = citations(s)
        if support and (not own or not any(c in support and backs(s, c) for c in own)):
            best = max(support, key=lambda sid: coverage(s, support[sid]))
            if backs(s, best) and best not in own:
                # uncited: add the citation; mis-cited (the model cited a source that does not back the
                # sentence, but another source it cited does): replace it
                s = (CITATION.sub("", s).rstrip() if own else s) + f" [{best}]"
                attached += 1
        out.append(s)
    return (" ".join(out), attached) if attached else (text, 0)


APPROACHES = {"A": run_a, "B": run_b}


def run(approach: str, scoped: ScopedStore, question: str, llm, retriever: Retriever | None = None,
        trace: Trace | None = None) -> Result:
    trace = trace or Trace("resolve", approach=approach, customer_id=scoped.customer_id)
    before = dict(getattr(llm, "usage", {}))
    result = APPROACHES[approach](scoped, question, llm, retriever or get_retriever(), trace)
    result.model_answer = result.answer
    if not result.abstained:
        with trace.span("attribute") as s:
            result.answer, result.stripped_citations = strip_unretrieved(result.answer, result.retrieved,
                                                                         scoped.visible_source_ids())
            result.answer, s["attributed"] = attribute_citations(result.answer, result.retrieved,
                                                                 runtime("attribution_min_coverage"))
            s["stripped"] = len(result.stripped_citations)
            s["uncited_left"] = sum(1 for x in sentences(result.answer) if not citations(x))
        if result.stripped_citations:
            result.steps.append(f"strip_citations:{len(result.stripped_citations)}")
        if s["attributed"]:
            result.steps.append(f"attribute:{s['attributed']}")
        with trace.span("claim_check", threshold=runtime("claim_support_threshold")) as s:
            result.claim_check = check_answer(result.answer, result.retrieved, runtime("claim_support_threshold"))
            for k in ("verified", "unsupported", "critical", "uncited", "min_support", "passed"):
                s[k] = result.claim_check[k]          # counts and scores only, never claim text
        cc = result.claim_check
        result.steps.append(f"claim_check:{cc['verified']}/{len(cc['claims'])} verified")
    if before:  # real models count every call (grade, rewrite, verify), not just the draft
        result.usage = {k: llm.usage[k] - before[k] for k in before}
    return result
