PY ?= python3

.PHONY: test eval eval-test freeze play serve serve-fastapi mcp ask compare retrievers verifier sweep

play:            ## Resolver Lab (missions, A vs B, trace, scoreboard) on http://127.0.0.1:8000/
	$(PY) -m resolver serve --port 8000

test:            ## unit + isolation + interface tests (no network)
	$(PY) -m unittest discover -s tests -t .

eval:            ## A vs B on the dev split
	$(PY) -m resolver eval --split dev

retrievers:      ## retrieval-only hit@5 / MRR: bm25 vs vector vs hybrid (dev golden + probes)
	$(PY) -m resolver retrievers --split dev
	$(PY) -m resolver retrievers --set probes

verifier:        ## how good is the claim checker? AUROC on evals/claim_checks.jsonl
	$(PY) -m resolver verifier

sweep:           ## make sweep RUN=runs/<run_id>  (risk-coverage table, no model calls)
	$(PY) -m resolver sweep $(RUN)

eval-test:       ## A vs B on the frozen held-out split (run `make freeze BY=name` first)
	$(PY) -m resolver eval --split test

freeze:          ## freeze the held-out split before the first test run
	$(PY) -m resolver freeze --by $(BY)

serve:           ## decision API, standard library
	$(PY) -m resolver serve --port 8000

serve-fastapi:   ## decision API, FastAPI (pip install -e ".[api]")
	uvicorn resolver.api_fastapi:app --port 8000

mcp:             ## MCP server on stdio for one customer
	RESOLVER_CUSTOMER_TOKEN=$${RESOLVER_CUSTOMER_TOKEN:-demo-acme} $(PY) -m resolver mcp

ask:             ## make ask Q="How many webhook retries happen?" [TOKEN=demo-globex]
	$(PY) -m resolver ask "$(Q)" --token $(or $(TOKEN),demo-acme)

compare:         ## make compare Q="Does Pipewise support OIDC?" [TOKEN=demo-globex]  (A and B side by side)
	$(PY) -m resolver ask "$(Q)" --token $(or $(TOKEN),demo-acme) --approach AB
