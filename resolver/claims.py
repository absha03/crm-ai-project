"""Claim-level fact check: the last guard before an answer leaves the service.

A citation proves the model pointed at a passage, not that the passage says what the sentence says.
So every sentence is split into atomic claims and each claim is scored against the text of the sources
it cites (retrieved, in scope). The answer is only as trustworthy as its weakest claim:

    verified     support >= threshold and every number in the claim appears in the cited text
    unsupported  support below threshold
    critical     a number (limit, price, version, duration) or a specific name (plan, provider, algorithm,
                 region, role: a capitalised word or a token with digits) that the cited text does not contain
    uncited      no citation at all (attribution already had its chance)

`passed` is True only if every claim is verified. The scorer is lexical (content-term coverage), so it is
fast, deterministic and free, and it is measured on its own labelled set (`python -m resolver verifier`,
AUROC) before its threshold is trusted. B's LLM verify step still checks meaning; this gate runs for
both approaches and cannot be talked out of a missing number.

Ideas from "retrieve, constrain, verify, abstain" RAG designs (claim-level gate, weakest-claim rule,
strip invented citations) and from rubric-based evaluators (severity levels, list what was verified).
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass

from .retrieval import Hit
from .text import CITATION, citations, coverage, sentences, terms

_CLAUSE = re.compile(r";\s+|,\s+(?:and|but|so|then)\s+|\s+(?:and then|but)\s+")
MIN_CLAIM_TERMS = 3        # shorter fragments are merged back into the previous claim


@dataclass
class Claim:
    text: str
    cited: list[str]
    support: float
    status: str                      # verified | unsupported | critical | uncited
    missing: list[str]               # numbers and specific names absent from the cited text

    def as_dict(self) -> dict:
        return asdict(self)


def split_claims(sentence: str) -> list[str]:
    """Split one sentence (citations removed) into independently checkable clauses."""
    bare = CITATION.sub("", sentence).strip()
    out: list[str] = []
    for part in (p.strip(" ,.") for p in _CLAUSE.split(bare)):
        if not part:
            continue
        if out and len(terms(part)) < MIN_CLAIM_TERMS:
            out[-1] = f"{out[-1]}, {part}"
        else:
            out.append(part)
    if len(out) > 1 and len(terms(out[0])) < MIN_CLAIM_TERMS:
        out[1] = f"{out[0]}, {out[1]}"
        out.pop(0)
    return out or ([bare] if bare else [])


ALWAYS_KNOWN = {"pipewise", "crm"}          # the product's own name is not a claim about a source


def numbers(text: str) -> set[str]:
    return {w for w in terms(text) if w.isdigit()}


def specifics(claim: str) -> set[str]:
    """Numbers, plus names: capitalised words after the first word, and tokens that mix letters and digits
    (MD5, UTF-16, TLS 1.2). Swapping one of these ("Starter" for "Growth", "Yahoo" for "Gmail") keeps
    term coverage high, so coverage alone cannot catch it."""
    claim = CITATION.sub("", claim)               # "[T-1003]" is a citation, not the number 1003
    words = re.findall(r"[A-Za-z0-9][\w-]*", claim)
    names = {w for i, w in enumerate(words) if i > 0 and (w[0].isupper() or (re.search(r"\d", w) and re.search(r"[A-Za-z]", w)))}
    return (numbers(claim) | {t for w in names for t in terms(w)}) - ALWAYS_KNOWN


def source_texts(hits: list[Hit]) -> dict[str, str]:
    texts: dict[str, str] = {}
    for h in hits:
        texts[h.chunk.source_id] = f"{texts.get(h.chunk.source_id, '')} {h.chunk.title}. {h.chunk.text}"
    return texts


def score_claim(claim: str, cited: list[str], texts: dict[str, str], threshold: float) -> Claim:
    if not cited:
        return Claim(claim, [], 0.0, "uncited", sorted(specifics(claim)))
    support_text = " ".join(texts.get(c, "") for c in cited)       # a citation that was not retrieved adds nothing
    support = round(coverage(claim, support_text), 3) if support_text.strip() else 0.0
    missing = sorted(specifics(claim) - terms(support_text))
    status = "critical" if missing else "verified" if support >= threshold else "unsupported"
    return Claim(claim, cited, support, status, missing)


def check_answer(text: str, hits: list[Hit], threshold: float) -> dict:
    texts = source_texts(hits)
    claims = [score_claim(c, citations(s), texts, threshold) for s in sentences(text) for c in split_claims(s)]
    counts = {k: sum(c.status == k for c in claims) for k in ("verified", "unsupported", "critical", "uncited")}
    return {"claims": [c.as_dict() for c in claims], "threshold": threshold,
            "min_support": min((c.support for c in claims), default=0.0),
            "passed": bool(claims) and counts["verified"] == len(claims), **counts}


def strip_unretrieved(text: str, hits: list[Hit], in_scope: set[str]) -> tuple[str, list[str]]:
    """Drop citations of in-scope sources the model never saw in this request (invented or remembered ids).

    Citations outside the customer's scope are kept on purpose: the output guard must see them and
    escalate, because that is a possible leak, not a typo."""
    retrieved = {h.chunk.source_id for h in hits}
    stripped = [c for c in citations(text) if c not in retrieved and c in in_scope]
    for c in stripped:
        text = re.sub(rf"\s*\[{re.escape(c)}\]", "", text)
    return text, stripped
