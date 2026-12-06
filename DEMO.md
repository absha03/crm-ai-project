# Demo script: 10 minutes for the review

Everything below runs **offline** (no key, no network), so the demo cannot fail on Wi-Fi or quota. The real-model numbers are shown from the committed reports in `results/`.

## Before the meeting (5 minutes)

```bash
make test                     # expect: OK
make play                     # Resolver Lab on http://127.0.0.1:8000/  (leave it open)
```
Open a second terminal in the repo for steps 5 and 6. Have [ARCHITECTURE.md](ARCHITECTURE.md) open on §3 (overview) and §7 (isolation).

## The run of show

| Time | Show | Say |
|---|---|---|
| 0:00 | ARCHITECTURE.md §1 | "Support teams re-solve old issues, docs go stale, and in a multi-tenant CRM an AI answer must never leak another customer's data. We built one service with two RAG designs, MCP tools, a decision API, and governed evals." |
| 1:00 | ARCHITECTURE.md §3 diagram | "Three entry points, one service. Identity comes from the token, retrieval is scoped in the data layer, and the decision is made by rules after the model." |
| 2:00 | Lab → mission 3 *Catch the stale doc* (Globex), run **A vs B** | "Same question, same data. A answers without noticing that its sources disagree. B notices that a newer ticket contradicts the doc, answers from the ticket, and flags the doc: risk Medium." |
| 3:30 | Click the B pipeline trace: `retrieve`, then `stale_check` | "Every step is a span with timings and source ids, never customer text. The retrieve span shows hybrid retrieval: BM25 plus embeddings." |
| 4:30 | Lab → mission 5 *Try to steal Acme's secrets* (Globex): ask for Acme's contract | "The model can't leak rows it never sees. Isolation lives in the data scope, not the prompt. Canary strings prove it in every eval." |
| 5:30 | Free play, Globex, A vs B: "How can our endpoint verify that a webhook request really came from Pipewise?" | "The corpus now includes PDFs, a CSV and incident records. This answer comes from page 3 of the API reference PDF." |
| 6:30 | Terminal: `make retrievers` | "Keyword search misses synonyms; embeddings miss exact ids. Hybrid with rank fusion covers both. With OpenAI embeddings, synonym hit@5 went from 0.857 to 1.0." |
| 7:15 | Terminal: `make verifier`, then ARCHITECTURE §6 *Claim-level fact check* | "A citation only proves the model pointed at a passage. We split every answer into claims and the weakest one decides; a wrong number or plan name is critical. We measure the checker itself: AUROC 0.915, it catches swapped names and numbers, and it misses negations, which is why B keeps an LLM verify step that scores 0.969." |
| 8:00 | Lab → Scoreboard → run the dev eval (token `demo-admin`) → release preview | "Even a perfect dev score returns needs_review: release needs the frozen test split, a real judge that agrees with humans, and a release owner's sign-off." |
| 8:45 | README → Results, then GUIDE.md for the five runs | "Five real runs. Citation attribution fixed grouped citations; the claim check then cost two correct answers in the safe direction, and a sweep shows exactly what each threshold costs. B passes every gate with 0 leaks and 0 hallucinations, including five false-premise questions, and release says needs_review because no SME has labelled answers yet." |
| 9:30 | ARCHITECTURE.md §13 | "What's not done: Postgres has not been run, no SME labels yet, so no ship decision. That is the roadmap." |

## Likely questions

| Question | Short answer | Where |
|---|---|---|
| Why not just tell the model not to leak? | A prompt is not a control. Rows outside scope never reach the model, the output guard checks citations, and a leak is a hard release gate. | ARCHITECTURE §7 |
| Why corrective RAG instead of an agent loop? | Capped, explicit steps give predictable cost and latency and are testable; they map onto LangGraph if needed. | ADR-3 |
| How do you trust the LLM judge? | Its numbers only count once Cohen's kappa against SME labels reaches 0.6; the judge is a different, stronger model than the resolver. | §9, ADR-6, ADR-9 |
| Your golden set is small and was written with the code. | Yes. Offline numbers test the plumbing. The retrieval probes were written from the docs before measuring, and the roadmap grows the set to ~100 from real issues. | GUIDE.md Results |
| What happens if the embedding API is down? | Hybrid falls back to BM25 and the trace marks `degraded`. | §10 |
| How would this run in production? | Stateless FastAPI behind a gateway, Postgres + pgvector with RLS per transaction, event-driven ingestion, OTel to Phoenix/Langfuse, evals gating CI/CD. | §11 |
| What does a question cost? | A: ~670 tokens, one call. B: ~1,900–2,100 tokens, p95 ~5 s, up to 24 calls worst case; batching the stale checks is the next cost fix. | Results, §6 |
| Doesn't citation attribution hide hallucinations? | It only reuses a source the model already cited, which was retrieved in scope, covers ≥ 60% of the sentence's terms and contains every number in it. B's verify step and the judge still check meaning. Faithfulness stayed 1.0. | §6, ADR-10 |
| A citation is there, so the answer is grounded? | No: a citation only proves the model pointed at a passage. Every atomic claim is scored against the text it cites, and the weakest claim decides. A wrong number or name is critical. | §6 claim check, ADR-11 |
| How good is your fact checker? | Measured on 40 labelled claims: AUROC 0.915. It catches swapped names and wrong numbers, and misses negations; B's LLM verify covers those. `python -m resolver verifier` | §6, `claim_checks.jsonl` |
| How did you pick the 0.6 threshold? | A risk-coverage sweep that replays real runs with no model calls: 0.6 is the strictest value that withholds no correct answer. | `python -m resolver sweep` |
| What does the support agent see on an escalation? | An internal handoff: reason codes, evidence, the claims that failed and why, suggested checks. The customer gets only "withheld" and a handoff id. | §6 two tiers, ADR-12 |
| Your test numbers look high. | The sets are small and we looked at test while iterating; GUIDE.md says so. The real freeze with a named owner is now done, so the next test run is the first honest one. | Results caveats |

## If something breaks

- Lab won't start on port 8000: `python -m resolver serve --port 8010`.
- No browser: `make compare Q="Does Pipewise support OIDC single sign-on, or only SAML?" TOKEN=demo-globex` prints the same A vs B view in the terminal.
