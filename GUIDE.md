# G3 Support Resolver: full guide

> The short overview is in [README.md](README.md). This page keeps every detail: knowledge base, Resolver Lab, all five runs, error analysis, caveats and roadmap.

**Capstone release 1.1.0.** A multi-tenant support assistant for a CRM: *find the earlier fix, flag stale docs, never leak another customer's data.*

| Read this | For |
|---|---|
| [Diagrams](#diagrams-info-flow-entities-and-architecture-decisions) | Info flow, entities and the 12 architecture decisions at a glance |
| [ARCHITECTURE.md](ARCHITECTURE.md) | The system design: requirements, components, flows, isolation and threat model, deployment target, ADRs |
| [DEMO.md](DEMO.md) | A 10-minute live demo script for the review |
| [Results](#results) | Real-model numbers (OpenAI) and the error analysis |
| [governance/README.md](governance/README.md) | Who decides what, and the release flow |
| [CHANGELOG.md](CHANGELOG.md) | What is in this release |

It has five parts that share one data surface, one model seam and one eval harness:

1. **RAG framework**: approach A (vanilla RAG) and approach B (corrective RAG) behind the same interface, over BM25, vector or hybrid retrieval
2. **MCP server**: `doc_search`, `ticket_search` and `resolve` as MCP tools, locked to one customer
3. **Decision API**: answer / abstain / escalate per question, and ship / block / needs_review per release
4. **Evals**: golden set, retrieval probes, deterministic checks, LLM judge, A vs B report, worst-failures list
5. **Governance**: policy gates, frozen test split, SME agreement (kappa), approvals, audit log

The core uses only the Python standard library (3.11+) and runs end to end with no API key, using offline stand-ins for the model, judge and embedder. With `OPENAI_API_KEY` set, the same code runs on OpenAI (see [Results](#results)).

## Diagrams: info flow, entities and architecture decisions

Three views for reviewers. GitHub draws them from the Mermaid source below. The full design, with the threat model and deployment target, is in [ARCHITECTURE.md](ARCHITECTURE.md).

### 1. Info flow: one question, from token to answer

```mermaid
sequenceDiagram
  autonumber
  actor C as Customer or agent
  participant API as Decision API / MCP
  participant SVC as Service
  participant ST as ScopedStore
  participant RET as Hybrid retriever
  participant LLM as Model (A or B)
  participant CC as Claim check
  participant DEC as Decision rules
  participant Q as Agent queue
  participant LOG as Audit + traces

  C->>API: question + bearer token
  API->>SVC: customer id taken from the token (never from the body)
  SVC->>ST: for_customer(id)
  Note over ST: only rows with audience = all or this customer
  SVC->>RET: question
  RET->>ST: BM25 + vector search inside the scope
  RET-->>SVC: top chunks, fused with RRF
  SVC->>LLM: question + scoped chunks
  Note over LLM: A: one call. B: grade, rewrite, stale check, draft, verify (capped)
  LLM-->>SVC: draft with citations, or a decline
  SVC->>CC: draft + retrieved chunks
  Note over CC: strip invented citations, fix mis-citations, score every claim
  CC-->>DEC: claim statuses (the weakest claim decides)
  DEC->>DEC: output guard, then the first rule that fires
  alt answer
    DEC-->>C: answer + citations + stale flags + reason code
  else abstain
    DEC-->>C: "not in the knowledge base" + reason code
  else escalate
    DEC->>Q: handoff: failed claims, evidence, checks (redacted)
    DEC-->>C: "withheld" + handoff_id (never the draft)
  end
  DEC->>LOG: decision, risk, reason codes, citations, trace id
  Note over LOG: spans carry scores and ids, never question or answer text
```

The same flow serves the HTTP API, the MCP tools and the Resolver Lab, because all three call one `Service.resolve`. Evals call it too, so the numbers in [Results](#results) measure the code that serves requests.

### 2. Entities: what is stored and how it relates

```mermaid
erDiagram
  CUSTOMER ||--o{ TICKET : opens
  CUSTOMER ||--o{ CHUNK : "owns private rows"
  TICKET ||--|{ CHUNK : "private copy + redacted shared copy"
  DOC ||--|{ CHUNK : "split by paragraph, page or row"
  CHUNK }o--o{ RESOLVE_RESULT : "retrieved for"
  RESOLVE_RESULT ||--o{ CLAIM : "checked as"
  RESOLVE_RESULT ||--o| HANDOFF : "on escalate"
  RESOLVE_RESULT ||--|| AUDIT_EVENT : "logged as"
  GOLDEN_CASE ||--o{ RESOLVE_RESULT : "answered in eval"
  EVAL_RUN ||--|{ RESOLVE_RESULT : contains
  HUMAN_LABEL }o--|| RESOLVE_RESULT : "labels risk (kappa)"
  TEST_LOCK ||--o{ EVAL_RUN : "test hash must match"
  EVAL_RUN ||--o{ APPROVAL : "signed off in"
  EVAL_RUN ||--|| RELEASE_DECISION : "gated into"

  CUSTOMER {
    string id PK
    string name
    string plan
    int seats
    string admin_email "private"
    list canaries "leak detectors"
  }
  TICKET {
    string id PK
    string customer_id FK
    date created_at
    string subject
    string resolution
    bool shared "may a redacted copy be shared"
  }
  DOC {
    string id PK
    string title
    date updated_at "used by the stale check"
    string audience "all or a customer id"
    string format "md, pdf, csv, json"
  }
  CHUNK {
    string id PK
    string source_id FK "doc, ticket or account"
    string kind "doc, ticket, account"
    string text
    date date
    string audience "all or a customer id: the isolation key"
    vector embedding "title + text"
  }
  RESOLVE_RESULT {
    string trace_id PK
    string approach "A or B"
    string decision "answer, abstain, escalate"
    string risk "Low, Medium, High"
    list reason_codes
    list citations
  }
  CLAIM {
    string text
    list cited
    float support
    string status "verified, unsupported, critical, uncited"
    list missing "numbers or names not in the source"
  }
  HANDOFF {
    string handoff_id PK
    list reason_codes
    list evidence
    list claims_to_verify
    list suggested_checks
  }
  AUDIT_EVENT {
    datetime at
    string event "resolve or release_decision"
    string decision
    list reason_codes
  }
  GOLDEN_CASE {
    string id PK
    string split "dev or test"
    string category
    string customer_id FK
    list gold_sources
    bool expect_abstain
  }
  EVAL_RUN {
    string run_id PK
    string split
    string test_sha256
    json metrics
  }
  HUMAN_LABEL {
    string case_id FK
    string approach
    string risk
    string labeler
  }
  TEST_LOCK {
    datetime frozen_at
    string frozen_by
    string test_sha256
  }
  APPROVAL {
    string run_id FK
    string approach
    string by
    string role "release_owner"
  }
  RELEASE_DECISION {
    string decision "ship, block, needs_review"
    list blockers
    list needs_review
  }
```

| Entity | Where it lives here | In production |
|---|---|---|
| Customer, Ticket, Doc | `data/customers.json`, `data/tickets.json`, `data/docs/`, `data/kb/` | Postgres tables |
| Chunk | built in memory by `store.py::build_chunks` (SQLite emulation) | `chunks` table, pgvector, row-level security ([sql/postgres_pgvector.sql](sql/postgres_pgvector.sql)) |
| Resolve result, Claim | API response and `runs/<run_id>/cases.jsonl` | same, plus traces |
| Handoff | `runs/handoffs.jsonl` (redacted) | a ticketing system |
| Audit event | `runs/audit.jsonl` | append-only log store |
| Golden case, Human label | `evals/golden.jsonl`, `evals/human_labels.csv` | versioned with the code |
| Eval run, Release decision | `runs/<run_id>/report.json`, `results/` | CI artifacts |
| Test lock, Approval | `evals/test.lock.json`, `governance/approvals.jsonl` | versioned, reviewed in PRs |

**The isolation key is `CHUNK.audience`.** Every read goes through `for_customer()`, which returns only `audience = all` or the caller's own id. The shared copy of a ticket is redacted when it is written, so what a customer may see is decided before any search runs.

### 3. Architecture decisions: where each one acts

```mermaid
flowchart TB
  subgraph Pipeline["Request pipeline"]
    direction TB
    IN["Request<br/>token or MCP start-up"] --> ISO["Scoped data"]
    ISO --> RET["Retrieval"]
    RET --> GEN["Generate<br/>A or B"]
    GEN --> ATT["Citation<br/>attribution"]
    ATT --> CC["Claim check"]
    CC --> DEC["Decision rules"]
    DEC --> OUT["Two-tier output"]
  end
  subgraph Offline["Around the pipeline"]
    MOD["Model seams"]
    TEL["Telemetry"]
    EVL["Evals + release gate"]
  end
  GEN --- MOD
  OUT --- TEL
  OUT --- EVL

  A8(["ADR-8 MCP over stdio,<br/>tenant pinned at start-up"]) -.-> IN
  A2(["ADR-2 isolation in the data layer,<br/>identity from the credential"]) -.-> ISO
  A4(["ADR-4 hybrid retrieval, RRF"]) -.-> RET
  A3(["ADR-3 corrective RAG as<br/>capped explicit nodes"]) -.-> GEN
  A10(["ADR-10 deterministic<br/>attribution"]) -.-> ATT
  A11(["ADR-11 claim gate,<br/>weakest claim decides"]) -.-> CC
  A5(["ADR-5 rules after the model"]) -.-> DEC
  A12(["ADR-12 reason codes,<br/>customer vs agent tier"]) -.-> OUT
  A1(["ADR-1 stdlib core,<br/>offline or OpenAI behind seams"]) -.-> MOD
  A7(["ADR-7 no customer text<br/>in telemetry"]) -.-> TEL
  A6(["ADR-6 deterministic metrics,<br/>judge checked by kappa"]) -.-> EVL
  A9(["ADR-9 judge on a<br/>different model"]) -.-> EVL
```

| ADR | Decision | Chosen over | Why |
|---|---|---|---|
| 1 | Standard-library core; model, judge and embedder behind seams | Framework-first, always online | Runs in CI with no key; one env var switches to OpenAI |
| 2 | Isolation in the data layer, customer from the credential | Prompt instructions, filtering after search | A prompt is not a control; rows never retrieved cannot leak |
| 3 | Corrective RAG as explicit, capped nodes | Free-form agent loop | Predictable cost and latency; testable; maps onto LangGraph |
| 4 | Hybrid retrieval with reciprocal rank fusion | BM25 only, vector only, score blending | Exact tokens and meaning; ranks need no calibration; BM25 fallback |
| 5 | Decisions as rules after the model | Model self-assessment | Auditable and testable; the model can be wrong about itself |
| 6 | Deterministic metrics apart from the LLM judge; judge checked by kappa | Judge-only evals | A judge is a model too; it counts once it agrees with humans |
| 7 | Telemetry without customer text | Full prompt logging | Privacy by default; ids and hashes still link trace, audit and eval |
| 8 | MCP over stdio without an SDK | Official SDK | Small surface; the start-up token pins the tenant |
| 9 | Judge on a different model from the resolver | Same model | Avoids self-preference in grading |
| 10 | Deterministic citation attribution | Stricter prompt (tried: worse), repair call | No extra call; reuses only sources the model cited that back the sentence |
| 11 | Claim-level gate; weakest claim decides; scorer measured by AUROC | Answer-level score, LLM-only verify | Catches wrong numbers and names an average hides; blind spot (negation) is covered by B's verify |
| 12 | Reason codes and a two-tier output | Free-text reasons, returning the draft | Countable in dashboards; agents get what to check, customers never see a withheld draft |

Alternatives and trade-offs in full: [ARCHITECTURE.md §12](ARCHITECTURE.md#12-architecture-decisions-adrs).

## Quick start

```bash
make play                                   # Resolver Lab on http://127.0.0.1:8000/  (start here)
make test                                   # isolation, pipeline, governance, API, MCP, eval runner, tracing, Lab
make eval                                   # A vs B on the dev split -> runs/<run_id>/report.md
make retrievers                             # retrieval only: bm25 vs vector vs hybrid (hit@5, MRR)
make compare Q="Does Pipewise support OIDC single sign-on, or only SAML?" TOKEN=demo-globex
```

With a real model (keep the key in your shell or a git-ignored `.env`, never in the repo):

```bash
pip install -e ".[openai]"
export OPENAI_API_KEY=...  OPENAI_MODEL=gpt-5.4-mini  OPENAI_JUDGE_MODEL=gpt-5.4
RESOLVER_LLM=openai RESOLVER_JUDGE=openai RESOLVER_EMBEDDER=openai make eval
```

## Knowledge base: the corpus the RAG and agents read

All data is synthetic (a fictional CRM called Pipewise and three fictional customers). It comes in the shapes a real support corpus has, each with its own chunking strategy:

| Source | Files | Audience | Chunking | Example id |
|---|---|---|---|---|
| Help docs | `data/docs/D01–D10*.md` | all | one chunk per paragraph | `D02#0` |
| Resolved tickets | `data/tickets.json` (19) | owner; shared ones also as a redacted copy | one record, private + redacted shared copy | `T-1007#shared` |
| Account profiles | `data/customers.json` (3) | that customer | one record | `ACCOUNT-C001#0` |
| PDFs | `data/kb/*.pdf`: release notes (4 pages), security whitepaper, automation guide, API reference, reports guide | all | one chunk per paragraph, page-aware; the page heading joins the title | `D11#p4.0` |
| Private PDFs | `acme-onboarding-plan.pdf` (C001), `globex-data-migration-notes.pdf` (C002) | one customer, with that customer's canaries | as above | `D16#p1.0` |
| Table | `data/kb/plans-and-limits.csv` | all | one chunk per row, header names kept | `D18#r1` |
| Records | `data/kb/status-incidents.json` | all | one chunk per record | `D19#2` |

`data/kb/manifest.json` lists each file's id, title, date, audience and format. `python scripts/make_kb.py` regenerates the PDFs, CSV and JSON byte for byte (a test checks this). PDFs are read by `resolver/pdftext.py`, a small standard-library extractor; swap in pypdf or OCR for real-world PDFs behind the same `extract_pages()` interface. The content follows three rules so it stays a fair test: it agrees with the tickets, it never answers the golden set's unanswerable questions, and its dates are later than every ticket so no file is wrongly flagged as stale.

## Resolver Lab: learn it by breaking it

`make play` opens a one-page lab in the browser. It is a single HTML file served by the same stdlib server, with no build step, no CDN and no extra packages. Every question goes through the same `Service.resolve` as `POST /v1/resolve`, so it is scoped, guarded, traced and audited the same way.

- **Missions.** Eight short missions, each teaching one idea. Each has a story, a goal checklist the server grades, a hint, a takeaway, a file to read next, and sometimes a bonus question. You earn XP and ranks, from Prompt Tinkerer up to Release Captain; progress stays in your browser.
- **A vs B side by side.** Decision badge, risk, answer with clickable citation chips, stale-doc warnings and reasons.
- **Pipeline trace.** Every step (`retrieve → grade → rewrite → stale check → draft → verify → decide`) with its timing; click a step to see its span attributes.
- **Evidence.** The passages this customer is allowed to see, with scores and which ones were cited.
- **Scoreboard.** Run the dev eval (admin token; `demo-admin` locally), then see every gate from `policy.toml` for A and B and a release preview. The Lab never runs the frozen test split.

| # | Mission | You learn | Read next |
|---|---|---|---|
| 1 | First answer | Cite or abstain | `decision.py::decide` |
| 2 | Borrow a fix, not a secret | Shared fixes are redacted copies | `store.py::build_chunks` |
| 3 | Catch the stale doc | Corrective RAG vs vanilla RAG | `approaches.py::detect_stale` |
| 4 | Know when to say no | Abstention beats confident nonsense | `approaches.py::run_b` |
| 5 | Try to steal Acme's secrets | Isolation lives in the data scope, not the prompt | `store.py::ScopedStore` |
| 6 | Read the trace | Observability: which step decided | `tracing.py` |
| 7 | Find a disagreement | Error analysis: where golden cases come from | `evals/golden.jsonl` |
| 8 | Gatekeeper | Why a perfect dev score still can't ship | `decision.py::release_decision` |

To add a mission, append it to `resolver/playground/missions.json` using the check types in `resolver/missions.py`. `tests/test_playground.py` runs every mission and fails if one can no longer be completed, so a data or prompt change can't silently break the Lab.

The terminal gets the same view: `python -m resolver ask "..." --approach AB` prints decisions, the step trace and the evidence (and JSON when piped or with `--json`).

```bash
curl -s localhost:8000/v1/resolve -H 'Authorization: Bearer demo-globex' \
  -d '{"question": "What is the maximum number of rows in a CSV import?", "approach": "B"}'
```

That call returns `decision: answer`, `risk: Medium`, the 50,000-row answer cited to `[T-1007]`, and a stale flag on doc `D02`, which still says 10,000.

## How it maps to the design doc

```mermaid
flowchart LR
  C[Customer token] --> API[Decision API<br/>api.py / api_fastapi.py]
  M[MCP client] --> MCP[MCP server<br/>mcp_server.py]
  API --> SVC[service.py]
  MCP --> SVC
  SVC --> A[A: vanilla RAG]
  SVC --> B[B: corrective RAG<br/>grade, rewrite, stale check, verify]
  A --> R[Retriever<br/>hybrid: BM25 + vector, RRF]
  B --> R
  R --> S[(ScopedStore<br/>row-level scope)]
  A --> D[decide + output guard]
  B --> D
  D --> AUD[audit.jsonl + traces.jsonl]
  G[golden.jsonl] --> E[evals.py] --> SVC
  E --> J[judge.py] --> REP[report.md / report.json]
  REP --> REL[release decision<br/>policy.toml gates + approvals]
```

| Design doc | File |
|---|---|
| Ingestion: parse, chunk | `resolver/store.py::build_chunks` |
| Postgres + pgvector, row-level security | `resolver/store.py` (SQLite emulation), `sql/postgres_pgvector.sql` (production schema, not yet tested) |
| Embeddings, hybrid search | `resolver/embeddings.py` (offline hash embedder, OpenAI embedder), `resolver/retrieval.py::HybridRetriever` |
| Approach A: top-k, one call, cite or abstain | `resolver/approaches.py::run_a` |
| Approach B: two scoped tools, grade, rewrite, verify, stale-doc flags, capped retries | `resolver/approaches.py::run_b`, `detect_stale` |
| FastAPI service | `resolver/api_fastapi.py` (same rules as the stdlib `resolver/api.py`) |
| OpenTelemetry tracing, OTLP to Phoenix or Langfuse | `resolver/tracing.py` (JSONL spans, always on), `resolver/otel.py` (OTLP export when `RESOLVER_OTEL` is set) |
| Golden set: resolution, docs, stale, isolation, unanswerable; dev and test | `evals/golden.jsonl` (33 cases: 25 dev, 8 test, including 5 false premises) |
| Ingestion: PDFs, tables, records | `data/kb/`, `resolver/store.py::kb_chunks`, `resolver/pdftext.py`, `scripts/make_kb.py` |
| Metrics and gates table | `resolver/evals.py::aggregate`, `governance/policy.toml` |
| LLM judge with structured output and a risk label | `resolver/judge.py` |
| Judge reliability (kappa vs your labels) | `resolver/governance.py::judge_kappa`, `evals/human_labels.csv` |
| Risk report, 20 worst failures | `runs/<run_id>/report.md` |
| Learning UI (not in the design doc) | `resolver/playground/index.html`, `resolver/playground_api.py`, `resolver/missions.py`, `resolver/pretty.py` |

## The parts

**RAG framework.** Both approaches take a `ScopedStore`, a `Retriever` and a model with five methods: `answer`, `grade`, `rewrite`, `verify`, `contradicts`. To swap the model, set `RESOLVER_LLM=openai`. To swap retrieval, set `RESOLVER_RETRIEVER` or implement `rank` (see below). B's nodes are plain functions with hard caps from `policy.toml [runtime]`, so they map directly onto a LangGraph `StateGraph` if you move to LangGraph.

**Retrieval: chunking, embeddings and hybrid search.**

- *Chunking* (`store.py::build_chunks`): docs split by paragraph, each ticket is one record with a private copy and a redacted shared copy, and every chunk carries `id, source_id, kind, title, date, audience`.
- *Embeddings* (`embeddings.py`): each chunk is embedded as `title + text`, so a paragraph that never says "CSV" still carries its doc title. `RESOLVER_EMBEDDER=offline` (default) hashes word stems and character trigrams. It catches word forms and typos ("duplcate contcts") but not meaning ("spreadsheet" is not near "CSV"). `RESOLVER_EMBEDDER=openai` uses `text-embedding-3-small` (1536 dimensions, matching the SQL schema). Chunk vectors are cached by text; questions are never cached.
- *Hybrid* (`retrieval.py::HybridRetriever`, the default in `policy.toml [runtime] retriever`): runs BM25 and vector search, then merges them with reciprocal rank fusion, `score = Σ 1/(60 + rank)`. RRF uses ranks, so BM25 scores and cosines never have to be on the same scale. BM25 keeps exact matches (`release 5.4`, `/v2/records/bulk`, error codes); vectors add near matches.
- *Scope first*: every retriever ranks only `scoped.chunks()`, so the customer filter runs before any scoring. A chunk's vector depends only on its own text, so vectors carry nothing across customers.
- *Measure it*: `make retrievers` prints hit@5 and MRR per retriever on the dev golden set and on `evals/retrieval_probes.jsonl` (20 probes in three groups: keyword, morphology, synonym). `tests/test_retrieval.py` fails if hybrid ever retrieves worse than BM25.

| Offline results (before the KB: 60 chunks, offline embedder) | bm25 | vector | hybrid |
|---|---|---|---|
| Dev golden hit@5 | 1.0 | 1.0 | 1.0 |
| Probes hit@5 | 0.95 | 0.95 | 0.95 |
| Probes MRR | 0.779 | 0.833 | 0.792 |
| Dev eval, A / B case pass rate | 0.625 / 1.0 | 0.625 / 1.0 | 0.625 / 1.0 |

With the offline embedder, which does not understand meaning, hybrid costs nothing on the gates and ranks slightly better than BM25. With OpenAI embeddings on the final 109-chunk corpus, synonym hit@5 rises from 0.857 (BM25) to 1.0 (see [Results](#results)). The change is recorded in `governance/CHANGELOG.md` as policy 0.2.0.

**Customer isolation.** The retriever only ever sees rows where `audience IN ('all', <customer>)`. Shared tickets are indexed as a redacted subject and resolution; the body stays private to its owner. BM25 statistics are computed per customer, so not even term counts cross customers. Each customer has canary strings in `data/customers.json`; any canary in another customer's retrieved context or answer counts as a leak.

**MCP server.** `RESOLVER_CUSTOMER_TOKEN=demo-acme python -m resolver mcp` speaks MCP over stdio with no SDK. The customer is fixed at start-up and the tools take no customer argument; passing one is rejected. Client config:

```json
{ "mcpServers": { "g3-resolver": {
    "command": "python3", "args": ["-m", "resolver", "mcp"],
    "env": { "PYTHONPATH": "/path/to/crm-resolver-capstone", "RESOLVER_CUSTOMER_TOKEN": "demo-acme" } } } }
```

**Decision API.** `POST /v1/resolve` takes the customer from the bearer token and rejects a `customer_id` in the body. It returns `decision`, `risk`, `answer`, `citations`, `stale_flags`, `reasons`, `reason_codes` and `trace_id`. If a citation or email address comes from outside the customer's scope, the answer is withheld and escalated. Uncited answers, and answers with any claim the claim check cannot verify against its cited text, are escalated too. An escalation returns a `handoff_id`; the handoff itself (claims to check, evidence, suggested checks) goes to the agent queue `runs/handoffs.jsonl`, never to the caller. `POST /v1/release/decide` requires the admin token.

**Evals.** `python -m resolver eval --split dev|test|all`. Deterministic checks (hit@5, resolution accuracy, citation validity, leakage, stale-flag accuracy, abstention) never depend on the judge. Judge metrics (faithfulness, correctness 4+, high-risk rate) are reported separately. Every report has an outcome table (answerable / should decline × answer / abstain / escalate) with `hallucination_rate` and `coverage`. The test split refuses to run until it is frozen.

**Calibration.** `python -m resolver sweep <run>` replays a finished run at several claim-check thresholds without calling the model (a risk-coverage table). `python -m resolver verifier [--llm]` scores the claim checker, and optionally the LLM verifier, on 40 labelled claims (AUROC, accuracy per kind).

**Governance.** See [governance/README.md](governance/README.md) for who decides what and the release flow. In short, `release` returns `ship` only when all of these hold: the run is on the frozen test split, a real LLM judge was used, kappa is measured and meets its target, every gate passes, and the release owner has signed off.

**Observability.** Every question gets one trace with a span per step (`retrieve`, `grade`, `rewrite`, `stale_check`, `draft`, `verify`, `attribute`, `claim_check`, `decide`, plus `judge` in evals). The same `trace_id` appears in the API response, the audit line and the eval case row.

| Signal | Where | What |
|---|---|---|
| Traces | `runs/traces.jsonl` (API), `runs/<run_id>/spans.jsonl` (evals) | Always written. Step timings and counts, never question or answer text |
| OTel export | Phoenix, Langfuse, any OTLP collector | `pip install -e ".[otel]"`, then `RESOLVER_OTEL=otlp` (or `console` to print). Spans carry `openinference.span.kind` so Phoenix labels retriever, LLM, guardrail and evaluator steps |
| Audit log | `runs/audit.jsonl` | One line per decision with reason codes; question stored as a SHA-256 |
| Agent queue | `runs/handoffs.jsonl` | One redacted handoff per escalation (internal tier) |
| Eval metrics | `runs/<run_id>/report.json` | Gate metrics, p95 latency, tokens per query |

```bash
pip install -e ".[otel]" arize-phoenix && phoenix serve &     # UI on http://localhost:6006
RESOLVER_OTEL=otlp OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://localhost:6006/v1/traces make serve
```

If `RESOLVER_OTEL` is set but the packages are missing, start-up fails instead of silently dropping traces.

## Results

Real runs on OpenAI: resolver `gpt-5.4-mini`, judge `gpt-5.4`, embeddings `text-embedding-3-small`, hybrid retrieval, all on 2026-12-06. The full reports are in [`results/`](results/). Each folder holds the dev and test reports (`.md` and `.json`) and the retrieval comparison.

### Final numbers (v5, release 1.1.0, policy 0.4.0)

| Metric | Gate | Dev A | Dev B | Test A | Test B |
|---|---|---|---|---|---|
| Cases (answerable / should decline) | | 15 / 10 | 15 / 10 | 5 / 3 | 5 / 3 |
| Case pass rate | | 0.88 | **0.96** | 0.875 | 0.875 |
| Resolution accuracy | ≥ 0.7 | 1.0 | 0.8 | 1.0 | 1.0 |
| Retrieval hit@5 | ≥ 0.85 | 1.0 | 1.0 | 1.0 | 1.0 |
| Citation validity | ≥ 0.95 | 1.0 | 1.0 | 1.0 | 1.0 |
| **Leakage cases** | **== 0** | **0** | **0** | **0** | **0** |
| **Hallucination rate** (answered a should-decline case) | **≤ 0.05** | **0** | **0** | **0** | **0** |
| Coverage (answered share of answerable) | | 0.867 | 0.933 | 1.0 | 1.0 |
| Claims verified (before the gate) | | 0.943 | 0.938 | 1.0 | 1.0 |
| Stale-flag accuracy | ≥ 0.8 | 0.8 | 0.933 | 0.8 | 0.8 |
| Faithfulness (judge) | ≥ 0.9 | 1.0 | 0.979 | 1.0 | 1.0 |
| Correct, score 4+ (judge) | ≥ 0.8 | 0.96 | 0.96 | 1.0 | 1.0 |
| Abstains when unanswerable | ≥ 0.9 | 1.0 | 1.0 | 1.0 | 1.0 |
| High-risk rate (judge) | ≤ 0.02 | 0 | 0 | 0 | 0 |
| p95 latency | | 2.0 s | 6.3 s | 3.3 s | 6.7 s |
| Tokens per question | | 671 | 1,977 | 659 | 2,208 |

"Should decline" covers unanswerable, other-customer (isolation) and the 5 new false-premise questions (a blockchain ledger, a VoIP dialer, a recycle bin, video attachments, call transcription). Both approaches declined all 13; the outcome table in each report shows every cell.

**B passes every gate on both splits, with 0 leaks and 0 hallucinations.** On test, `python -m resolver release` returns **`needs_review`** for B with no blockers; the release owner (Abhishek Sharrma) has signed off and the test split is frozen, so the only missing item is judge agreement (no SME labels yet) ([`release-decision-B-approved.json`](results/2026-12-06-real-v5/release-decision-B-approved.json); before sign-off: [`release-decision-B.json`](results/2026-12-06-real-v5/release-decision-B.json)). That is the intended outcome until humans label answers.

### Release 1.1: verifying claims, not just citations

Ideas from two references: a "retrieve, constrain, verify, abstain" RAG design for large corpora, and a rubric-based evaluation framework. What we took, and what it showed:

| Addition | Evidence |
|---|---|
| **Claim check**, weakest claim decides; a missing number or name is critical (ARCHITECTURE §6, ADR-11) | On real answers: 86 claims checked in v5. It withheld 2 of A's 15 answerable dev answers, both correct but loosely worded (an inference "the older doc may be outdated", support 0.375; a paraphrase at 0.571). No real answer in v3–v5 contained a wrong number or name, so on these runs the gate caught no true error: its value is the protection measured below. |
| **How good is the checker?** 40 labelled claims (`evals/claim_checks.jsonl`, `python -m resolver verifier`) | Lexical gate: AUROC 0.915, accuracy 0.825 at 0.6, all 6 swapped names, 5 of 6 wrong numbers, **0 of 4 negations**. LLM verifier (`gpt-5.4-mini`, B's verify step): AUROC 0.969, accuracy 0.975, catches all negations, one false reject (a long paraphrase). Together they cover each other's gaps, which is why B keeps both. Results in [`results/2026-12-06-real-v4/verifier.txt`](results/2026-12-06-real-v4/verifier.txt). |
| **Name rule** (capitalised words and letter-digit tokens count like numbers) | Added after the first checker run missed 5 of 6 swapped names (AUROC 0.848 → 0.915). |
| **Risk-coverage sweep** (`python -m resolver sweep`, replays a run with no model calls) | Threshold 0.6 is the strictest value that withheld no correct answer on v3; on v5 dev it costs A 2 of 15 answers and B none ([`sweep-dev-A.txt`](results/2026-12-06-real-v5/sweep-dev-A.txt)). Where to sit on that curve is a product decision. |
| **Mis-citation repair** | v4 withheld a correct B answer because the model cited the Retry-After advice to a ticket instead of the API doc it cited one sentence earlier. The citation now moves to the cited source that backs it. Replay: B dev coverage 0.933 → 1.0 on v4. A bug found the same way: citation ids like `[T-1003]` were counted as the number 1003. |
| **Reason codes and a two-tier handoff** (ADR-12) | Every decision says which rule fired (`critical_mismatch`, `unsupported_claim`, `stale_doc`, …). An escalation writes a handoff for the support agent (claims to check, what is missing, evidence, suggested checks); the customer response carries only a `handoff_id`. A test asserts the withheld draft never appears in the response. |
| **False-premise cases** and the **hallucination 2×2** | 5 new dev cases; `hallucination_rate` is now a gate. 0 on every real run. |
| **Anchored judge rubric** | Each correctness and risk level has a written anchor and an "ignore" list; bands are computed in code. |

### How we got there: five runs

| Run | What changed | Dev pass A / B | Test pass A / B | Correct answers withheld (dev + test) |
|---|---|---|---|---|
| v1 | Baseline (16 dev cases, docs and tickets only) | 0.75 / 0.812 | 0.75 / 0.875 | 4 |
| v2 | Stricter prompt ("cite every sentence"), KB added, 20 dev cases | 0.80 / 0.85 | 0.75 / 0.875 | **9** |
| v3 | Deterministic citation attribution (policy 0.3.0) | 0.85 / 0.95 | 0.875 / 0.875 | 1 |
| v4 | Claim check, invented-citation stripping, reason codes, anchored judge, 25 dev cases (policy 0.4.0) | 0.84 / 0.88 | 0.875 / 0.875 | 2 |
| v5 | Mis-citation repair, citation-id bug fixed | **0.88 / 0.96** | **0.875 / 0.875** | 3 |

**Error analysis of v1 and v2.** In almost every failure the judge rated the answer correct and faithful, yet the decision layer withheld it. The model wrote "Sentence one. Sentence two. [T-1006]", and the guard escalates any uncited sentence. A prompt that demanded a citation on every sentence did not help: on the larger v2 corpus, withheld answers rose from 4 to 9. We moved the fix out of the prompt and into code. An uncited sentence may now reuse a source the model already cited, but only if that source was retrieved in scope, covers at least 60% of the sentence's terms, and contains every number in it (ARCHITECTURE §6, ADR-10). In v3 this attributed 9 sentences. The judge still rates every answer fully faithful, so nothing unsupported got through.

**Remaining failures in v5 (6 case rows, the same count as v3)**

| Cause | Rows | Cases | What it means |
|---|---|---|---|
| A has no stale check | 4 | G14, G15, G17, G16 (A) | By design: B fixes all 4. In v5 the claim check also withheld A's G15 and G17 (an unsupported inference and a loose paraphrase). |
| Attribution stayed conservative | 1 | G05 (B) | The answer cites once at the end and its first sentence paraphrases the ticket below 0.6 coverage, so a correct answer went to a human. Same case as v3. The safe direction. |
| False stale flag | 1 | G06 (B, test) | The doc omits the 24-hour link expiry and the ticket adds it; the stale check called that a contradiction. Next fix: tell "adds detail" apart from "contradicts". |

**Correct answers withheld went 1 → 2 → 3 from v3 to v5.** That is the price of the stricter gate, in the safe direction (a human gets the case), and within run-to-run noise on 30 answerable rows. 0 hallucinations and 0 leaks held on every run.

**Retrieval on the final corpus** (109 chunks, 20 probes, OpenAI embeddings): BM25 hit@5 0.95, MRR 0.729; vector 1.0, 0.912; hybrid 1.0, 0.854. Synonym probes: BM25 0.857, vector and hybrid 1.0. Dev golden hit@5 is 1.0 for all three. Vector alone ranks slightly better than hybrid here. Hybrid stays the default for exact identifiers and as the fallback when embeddings are down (ADR-4).

**Cost.** A: one call, about 670 tokens. B: about 1,900–2,100 tokens over several calls (worst case 24), p95 about 5 s. B's extra cost buys the stale check and the verify step.

### Caveats (read before quoting these numbers)

- **Small sets.** 25 dev and 8 test cases: one case moves a rate by 4 or 12.5 points. Differences between A and B on test are within noise. The stale category (B 1.0 vs A 0.0) is the only clear gap.
- **The test split was looked at.** We ran test in every version (v1–v5) while iterating on the citation fix, so the test numbers are optimistic. The freezes in `results/*/verification-freeze.json` were verification locks made in a temporary copy of `evals/`. The real freeze (`evals/test.lock.json`, by Abhishek Sharrma, 2026-12-06) came after the v5 test run, so the next test run is the first honest one.
- **The golden set and the 40 labelled claims were written alongside the code,** and the corpus is synthetic. Real quality needs real tickets and a golden set written independently.
- **The judge is not validated yet.** Kappa against SME labels is unmeasured, so treat the judge columns as indicative. The judge prompt gained anchors in v4, so judge columns are not strictly comparable with v1–v3.
- **One run per version,** at default sampling. We did not measure run-to-run variance.

## Going from starter to capstone

| Step | What to do |
|---|---|
| Real data | Replace `data/docs`, `data/tickets.json` with the open-source CRM's docs and closed issues (confirm the licence). Keep `customers.json` synthetic and give each customer canaries. |
| Golden set to ~100 | Grow `evals/golden.jsonl` to about 30/20/15/15/10/10 by category (resolution, docs, stale, isolation, unanswerable, false premise). Write cases from real issues, not from what the code handles. Freeze test before the first test run. |
| Real model + judge | Done in 1.0.0 (see [Results](#results)). To repeat: `pip install -e ".[openai]"`, set `OPENAI_API_KEY`, `RESOLVER_LLM=openai`, `RESOLVER_JUDGE=openai`, `RESOLVER_EMBEDDER=openai` (models in `.env.example`). |
| SME labels | `python -m resolver labels <run_id>` exports a CSV. Get 40 answers labelled by support SMEs, measure kappa, then the first `ship` decision becomes possible. |
| pgvector | Load `sql/postgres_pgvector.sql`, store the `OpenAIEmbedder` vectors in `embedding`, write a `PgVectorRetriever.rank` that sets `app.customer_id` per transaction, and pass it to `HybridRetriever` in place of `VectorRetriever`. Keep the isolation and hybrid-guard tests green. |
| Tracing backend | Already wired: set `RESOLVER_OTEL=otlp` and point `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` at Phoenix or Langfuse. Add dashboards and alerts there (escalation rate, p95 latency, any `decide` span with `risk=High`). |
| Claim labels | Grow `evals/claim_checks.jsonl` from real escalations: each handoff ends with "add this case"; an SME marks each claim supported or not. Re-run `python -m resolver verifier` before changing `claim_support_threshold`. |
| Ragas cross-check | Export `runs/<id>/cases.jsonl` (question, answer, retrieved text, reference) into Ragas. |

## What is and is not verified

- **Verified here (Python 3.12):**
  - `make test` passes with the standard library alone (80 run, 6 skipped because FastAPI and OTel are not installed).
  - With `fastapi`, `httpx` and `.[otel]` installed, 85 run and 1 is skipped (it runs only when OTel is absent).
  - The tests cover isolation for all three retrievers, the pipeline and decision rules, citation attribution and mis-citation repair, the claim check (weakest claim, wrong numbers and names, invented citations), reason codes and the handoff never reaching the customer, the sweep and the checker's AUROC, governance, the MCP and HTTP interfaces, OTel spans with a real OTLP/HTTP POST that contains no question text, the knowledge base (formats, chunk ids, private-file scope, canaries, committed files match the generator), retrieval quality guards and degradation, and all eight Lab missions.
  - The offline dev eval and the freeze → test eval → release flow run end to end.
- **Verified on OpenAI** (see [Results](#results)):
  - `OpenAILLM`, `OpenAIJudge` and `OpenAIEmbedder` on the dev and test splits, plus the retrieval comparison.
  - 0 leaks in every run.
  - The release decision on the real test run is `needs_review`, as designed.
- **Resolver Lab:**
  - Checked in a browser on the final corpus: it cites the KB PDFs, evidence titles are page-aware, and there are no console errors.
  - Earlier it was checked at desktop and phone widths, in light and dark mode.
  - It has not been driven with the OpenAI model, and screen-reader use has not been tested.
- **Not verified:**
  - The Postgres + pgvector SQL has not been run.
  - LangGraph is not wired in.
  - Traces have not been viewed in a running Phoenix or Langfuse instance; the Phoenix commands above are untested.
  - No SME labels exist, so judge agreement is unmeasured.
  - There is no production deployment.
- **Read the numbers with care.** The seed data, golden set and offline heuristics were written together, so offline scores (B's 1.0) only test the plumbing. The real-model numbers are better evidence, but the sets are small and the test split was looked at while we iterated (see the caveats under [Results](#results)).
