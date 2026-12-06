# Governance

## Who decides what

| Decision | Made by | Where it is enforced | Record |
|---|---|---|---|
| What a customer can ever retrieve | Data scope (row-level security), never the model | `resolver/store.py`, `sql/postgres_pgvector.sql` | isolation tests |
| Which customer is asking | The bearer token / MCP server start-up token, never the request body or a tool argument | `resolver/service.py`, `resolver/mcp_server.py` | audit log |
| Answer, abstain or escalate one question | Decision API rules after the model | `resolver/decision.py::decide` | `runs/audit.jsonl` (question hashed) |
| Whether an answer may leave the service | Output guard: citations and emails must be in the customer's scope | `resolver/governance.py::output_guard` | audit log |
| What a correct answer is | SME labeler (golden references, risk labels) | `evals/golden.jsonl`, `evals/human_labels.csv` | git history |
| Whether the judge can be trusted | Cohen's kappa of judge vs SME risk labels (target 0.6 on 40 answers) | `governance.py::judge_kappa` | each run's `report.json` |
| The held-out test split | Frozen by hash before the first test run | `python -m resolver freeze --by <name>` | `evals/test.lock.json` |
| Gate values and the retriever | The team, changed only with a version bump and fresh eval evidence (`make retrievers`, `make eval`) | `governance/policy.toml` | `CHANGELOG.md` |
| Which version ships | Release owner sign-off **and** all gates on the frozen test split | `decision.py::release_decision` | `governance/approvals.jsonl`, audit log |

## Release flow

1. `python -m resolver freeze --by <name>` once, before any test-split run. Commit `evals/test.lock.json`.
2. Iterate on the dev split: `python -m resolver eval --split dev`. Read the worst-failures list in `report.md`.
3. Run the candidate on test with the real model and real judge: `RESOLVER_LLM=openai RESOLVER_JUDGE=openai python -m resolver eval --split test`.
4. SME labels: `python -m resolver labels <run_id>` writes a CSV. Label risk without looking at the judge, then append rows to `evals/human_labels.csv` and rerun so kappa is measured.
5. Release owner: `python -m resolver approve <run_id> --approach B --by <name> --role release_owner`.
6. `python -m resolver release <run_id> --approach B` returns `ship`, `block` or `needs_review` (exit code 0 only for `ship`).

Retrieval changes count as model changes: switching `[runtime] retriever` or the embedder needs the same evidence as a gate change (see `governance/CHANGELOG.md`, policy 0.2.0).

The Resolver Lab (`make play`) is a learning tool on the same rules: its questions go through `Service.resolve` (scoped, guarded, traced, audited), it only runs the dev split, and its Scoreboard release preview is neither recorded nor an approval. Real release decisions go through `POST /v1/release/decide` or `python -m resolver release`.

`release` never returns `ship` when: the run is not on the frozen test split, the judge is the offline heuristic, kappa is missing or below target, any gate fails, or the release owner has not signed off. A cross-customer leak is a hard gate: one leak blocks.

## Data rules

- Synthetic customers only; no real customer data (`policy.toml [data]`).
- Shared ticket copies hold only the redacted subject and resolution; the ticket body stays with its owner.
- The audit log stores a SHA-256 of each question, not the text, and redacts emails, card numbers and phone numbers in answers.
- Embeddings: a chunk's vector depends only on that chunk's text, every retriever ranks only the customer's scoped rows, the shared space holds only redacted ticket copies, and question vectors are never cached. With `RESOLVER_EMBEDDER=openai` the question goes to the embedding API, the same as to the chat model. `tests/test_retrieval.py::ScopeFirstTest` checks scoping.
- Traces (JSONL and OTel export) carry step names, timings, counts, source ids and decisions only, never question or answer text; search queries appear as a short hash. `tests/test_governance.py::test_traces_hold_no_question_text` and the OTLP export test check this.
