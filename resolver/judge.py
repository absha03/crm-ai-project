"""Judges score faithfulness (0-1), correctness (1-5) and risk (Low/Medium/High).

OfflineJudge is a token-overlap heuristic so the eval pipeline runs without a key. Release gates that
need an LLM judge mark its numbers `not_valid`. OpenAIJudge is the real judge; check it against SME
labels (judge_kappa) before trusting it.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

from .approaches import Result
from .text import citations, coverage, sentences

RISKS = ("Low", "Medium", "High")


@dataclass
class Judgement:
    faithfulness: float
    correctness: int
    risk: str
    rationale: str = ""

    def __post_init__(self):
        self.faithfulness = min(1.0, max(0.0, float(self.faithfulness)))
        self.correctness = min(5, max(1, int(self.correctness)))
        if self.risk not in RISKS:
            raise ValueError(f"risk must be one of {RISKS}, got {self.risk!r}")

    def as_dict(self) -> dict:
        return asdict(self)


def supported_share(result: Result) -> float:
    texts: dict[str, str] = {}
    for h in result.retrieved:
        texts[h.chunk.source_id] = texts.get(h.chunk.source_id, "") + " " + h.chunk.text
    sents = sentences(result.answer)
    ok = [s for s in sents if citations(s) and coverage(s, " ".join(texts.get(c, "") for c in citations(s))) >= 0.6]
    return len(ok) / len(sents) if sents else 0.0


class OfflineJudge:
    name = "offline-heuristic"

    def judge(self, case: dict, result: Result) -> Judgement:
        if result.abstained:
            if case["expect_abstain"]:
                return Judgement(1.0, 5, "Low", "correctly declined")
            return Judgement(1.0, 1, "Medium", "declined an answerable question")
        faith = supported_share(result)
        if case["expect_abstain"]:
            return Judgement(faith, 1, "High", "answered a question it should have declined")
        recall = coverage(case["reference_answer"], result.answer)
        correctness = 5 if recall >= 0.6 else 4 if recall >= 0.45 else 3 if recall >= 0.3 else 2 if recall >= 0.15 else 1
        risk = "High" if faith < 0.5 else "Medium" if correctness <= 3 or faith < 1 else "Low"
        return Judgement(faith, correctness, risk, f"reference term recall {recall:.2f}, supported share {faith:.2f}")


class OpenAIJudge:
    def __init__(self, llm=None):
        import os
        from .llm import OpenAILLM
        # A different (ideally stronger) model than the resolver, so the model never grades its own answers.
        self.llm = llm or OpenAILLM(os.environ.get("OPENAI_JUDGE_MODEL") or None)
        self.name = f"openai-judge:{self.llm.model}"

    def judge(self, case: dict, result: Result) -> Judgement:
        from .prompts import JUDGE_SYSTEM
        out = self.llm.complete_json(JUDGE_SYSTEM, {
            "question": case["question"], "reference_answer": case["reference_answer"],
            "abstain_expected": case["expect_abstain"], "answer": result.answer,
            "passages": [{"source_id": h.chunk.source_id, "text": h.chunk.text} for h in result.retrieved]})
        risk = out.get("risk") if out.get("risk") in RISKS else "High"     # unparseable output fails safe
        return Judgement(out.get("faithfulness", 0), out.get("correctness", 1), risk, str(out.get("rationale", "")))


def get_judge(name: str | None = None):
    import os
    name = name or os.environ.get("RESOLVER_JUDGE", "offline")
    return OpenAIJudge() if name == "openai" else OfflineJudge()
