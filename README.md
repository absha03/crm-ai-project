# CRM AI Support Resolver

A multi-tenant support assistant for a CRM: **find the earlier fix, flag stale docs, never leak another customer's data.**

**Release 1.1.0** · real OpenAI runs: **0 leaks, 0 hallucinations**, approach B passes every gate.

## What it does

- **Answers** support questions from docs and past tickets, with a citation on every claim
- **Declines or escalates** when the evidence is missing or a claim can't be verified
- **Isolates customers** in the data layer: one customer never sees another's data
- **Proves it** with evals, gates and a release decision that needs a human sign-off

Two approaches share one pipeline: **A** (vanilla RAG, one model call) and **B** (corrective RAG: grade, rewrite, stale-doc check, verify).

## See it working

![Resolver Lab: approach A vs B on the same question](docs/images/lab-a-vs-b.png)

*Same question, two approaches. A repeats the outdated SSO doc. B spots that a newer ticket contradicts it, answers from the ticket, flags doc D03 for a writer, and shows its pipeline trace and evidence.*

## How a question flows

```mermaid
flowchart TB
  Q["Question<br/>+ token"] --> S["Scoped data<br/>this customer + shared"]
  S --> R["Hybrid search<br/>BM25 + vector"]
  R --> M["Model<br/>A or B"]
  M --> C["Claim check<br/>weakest claim decides"]
  C --> D{"Decision"}
  D -->|answer| OK["Answer + citations"]
  D -->|abstain| NO["Not in the KB"]
  D -->|escalate| H["Agent handoff<br/>customer sees only an id"]
```

## Data model

```mermaid
erDiagram
  CUSTOMER ||--o{ TICKET : opens
  TICKET ||--|{ CHUNK : "private + redacted copy"
  DOC ||--|{ CHUNK : "split into"
  CHUNK }o--o{ RESULT : "retrieved for"
  RESULT ||--o{ CLAIM : "checked as"
  RESULT ||--o| HANDOFF : "on escalate"
  EVAL_RUN ||--|{ RESULT : contains
  EVAL_RUN ||--o{ APPROVAL : "signed off by"
```

`CHUNK.audience` (`all` or a customer id) is the isolation key: every read goes through `for_customer()`.

## Key architecture decisions

```mermaid
flowchart TB
  A["Isolation in the data layer, not the prompt"] --> B["Hybrid retrieval with rank fusion"]
  B --> C["Corrective RAG as capped steps"]
  C --> D["Claim check: weakest claim decides"]
  D --> E["Decision rules run after the model"]
  E --> F["Customer answer vs internal handoff"]
  F --> G["Ship only with frozen tests + human sign-off"]
```

All 12 decisions, with alternatives and reasons: [ARCHITECTURE.md §12](ARCHITECTURE.md#12-architecture-decisions-adrs).

## Results (real OpenAI run v5)

| Metric | Gate | A (dev / test) | B (dev / test) |
|---|---|---|---|
| Case pass rate | | 0.88 / 0.875 | **0.96 / 0.875** |
| Leakage | == 0 | 0 / 0 | **0 / 0** |
| Hallucination rate | ≤ 0.05 | 0 / 0 | **0 / 0** |
| Stale docs caught | | 0 of 4 | **4 of 4** |
| Tokens per question | | ~670 | ~2,000 |

Release decision: **`needs_review`**. Tests are frozen and the release owner has signed off; only expert labels for the judge are missing. Models: `gpt-5.4-mini` (resolver), `gpt-5.4` (judge), `text-embedding-3-small`.

## Run locally

Needs **Python 3.11+** and git. No packages to install and no API key: it runs offline by default.

```bash
git clone https://github.com/absha03/crm-ai-project.git
cd crm-ai-project
make play          # open http://127.0.0.1:8000/  (Ctrl+C to stop)
```

| Command | What it does |
|---|---|
| `make play` | Resolver Lab in the browser: ask questions, compare A and B, see the trace |
| `make test` | Full test suite, no network |
| `make eval` | A vs B on the dev split, report in `runs/` |
| `python3 -m resolver ask "How do I reconnect Outlook email sync?" --approach AB` | One question in the terminal |

No `make` (e.g. Windows)? Use `python -m resolver serve --port 8000` and `python -m unittest discover -s tests -t .`

Demo logins: `demo-acme`, `demo-globex`, `demo-initech` (one per customer), `demo-admin` (scoreboard). Try the API while `make play` runs:

```bash
curl -s localhost:8000/v1/resolve -H 'Authorization: Bearer demo-globex' -d '{"question": "What is the maximum number of rows in a CSV import?", "approach": "B"}'
```

**With OpenAI** (optional): `pip install -e ".[openai]"`, then set `OPENAI_API_KEY` and run with `RESOLVER_LLM=openai RESOLVER_JUDGE=openai RESOLVER_EMBEDDER=openai`. Keep the key in your shell or a git-ignored `.env`, never in the repo (see `.env.example`).

## Using the Resolver Lab

1. **Pick a mission** on the left (8 short lessons), or **Free play** to ask anything.
2. **Choose who you are**: Acme, Globex or Initech. You only see that customer's data plus shared docs.
3. **Type a question**, choose **A**, **B** or **A vs B**, and press **Run**.
4. **Read the result**: the decision (answer, abstain or escalate), risk, the answer with citation chips, and any stale-doc warning.
5. **Click a pipeline step** to see what it did, and open **Evidence** to see the passages it was allowed to use.
6. **Scoreboard** tab: enter `demo-admin` and press **Run dev eval** to score every dev case against the release gates.

![Scoreboard: gates and release preview for A and B](docs/images/scoreboard.png)

*Scoreboard after a dev eval with the offline stand-in model. "NOT VALID" marks numbers from the offline judge, so they are not release evidence; the real OpenAI numbers are in [Results](#results-real-openai-run-v5).*

## Repo map

| Path | What |
|---|---|
| `resolver/` | Pipeline, retrieval, claim check, decisions, API, MCP server, evals |
| `data/` | Synthetic CRM docs, tickets, customers, PDFs, CSV, JSON |
| `evals/` | Golden set (33 cases), labelled claims, test lock |
| `governance/` | Policy gates, approvals |
| `results/` | Real-model reports |

## Limits

- Small, synthetic data set (33 cases), written alongside the code
- Test cases were seen while iterating; the next test run is the first clean one
- No expert labels yet; Postgres + pgvector schema written but not run

## Learn more

[GUIDE.md](GUIDE.md) (full details and all five runs) · [ARCHITECTURE.md](ARCHITECTURE.md) (system design) · [DEMO.md](DEMO.md) (10-minute demo) · [CHANGELOG.md](CHANGELOG.md)
