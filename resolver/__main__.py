"""Command line: python -m resolver <command>. Run with -h for help."""
from __future__ import annotations

import argparse
import csv
import json
import sys

from . import config


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="resolver", description="G3 support resolver: RAG A/B, MCP, decision API, evals, governance")
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("ask", help="answer one question as a customer")
    a.add_argument("question")
    a.add_argument("--token", default="demo-acme", help="customer token from data/customers.json")
    a.add_argument("--approach", choices=["A", "B", "AB"], default="B", help="AB runs both side by side")
    a.add_argument("--json", action="store_true", help="raw JSON (the default when output is piped)")

    e = sub.add_parser("eval", help="run the golden set through A and B")
    e.add_argument("--split", choices=["dev", "test", "all"], default="dev")
    e.add_argument("--approaches", default="A,B")
    e.add_argument("--retriever", choices=["bm25", "vector", "hybrid"], help="default: policy [runtime] retriever")

    rv = sub.add_parser("retrievers", help="retrieval-only hit@5 and MRR: bm25 vs vector vs hybrid")
    rv.add_argument("--split", choices=["dev", "test", "all"], default="dev")
    rv.add_argument("--set", choices=["golden", "probes"], default="golden", help="probes = evals/retrieval_probes.jsonl")
    rv.add_argument("--json", action="store_true")

    sw = sub.add_parser("sweep", help="risk-coverage table: replay a run at several claim-check thresholds (no model calls)")
    sw.add_argument("run_dir", help="a run folder with cases.jsonl (runs/<id> or results/...)")
    sw.add_argument("--approach", choices=["A", "B"])
    sw.add_argument("--thresholds", default="0,0.3,0.4,0.5,0.6,0.7,0.8")
    sw.add_argument("--json", action="store_true")

    ve = sub.add_parser("verifier", help="how good is the claim checker? AUROC on evals/claim_checks.jsonl")
    ve.add_argument("--llm", action="store_true", help="also score the LLM verifier (RESOLVER_LLM=openai)")
    ve.add_argument("--json", action="store_true")

    f = sub.add_parser("freeze", help="freeze the held-out test split (hash lock)")
    f.add_argument("--by", required=True)

    l = sub.add_parser("labels", help="export a CSV for SME risk labels from a run")
    l.add_argument("run_id")

    ap = sub.add_parser("approve", help="record a sign-off for a run")
    ap.add_argument("run_id")
    ap.add_argument("--approach", choices=["A", "B"], required=True)
    ap.add_argument("--by", required=True)
    ap.add_argument("--role", required=True)
    ap.add_argument("--note", default="")

    r = sub.add_parser("release", help="ship / block / needs_review decision for a run")
    r.add_argument("run_id")
    r.add_argument("--approach", choices=["A", "B"], default="B")

    s = sub.add_parser("serve", help="start the decision API (stdlib server)")
    s.add_argument("--port", type=int, default=8000)

    sub.add_parser("mcp", help="start the MCP server on stdio (needs RESOLVER_CUSTOMER_TOKEN)")

    args = p.parse_args(argv)

    if args.cmd == "ask":
        from .service import Service
        svc = Service()
        customer = svc.customer_from_auth(f"Bearer {args.token}")
        approaches = ["A", "B"] if args.approach == "AB" else [args.approach]
        outs = {a: svc.resolve(customer, args.question, a, explain=True) for a in approaches}
        if args.json or not sys.stdout.isatty():
            print(json.dumps(outs if len(outs) > 1 else outs[approaches[0]], indent=2))
        else:
            from .pretty import render
            name = next(c["name"] for c in svc.store.customers if c["id"] == customer)
            print(render(outs, name, svc.llm.name))
    elif args.cmd == "eval":
        from .evals import run_eval
        report = run_eval(args.split, tuple(args.approaches.split(",")), retriever=args.retriever)
        print((config.RUNS_DIR / report["run_id"] / "report.md").read_text())
        print(f"Saved {config.RUNS_DIR / report['run_id']}/ (report.md, report.json, cases.jsonl, spans.jsonl)")
    elif args.cmd == "retrievers":
        from .evals import compare_retrievers
        out = compare_retrievers(args.split, probe_set=args.set)
        if args.json:
            print(json.dumps(out, indent=2))
        else:
            names = list(out["summary"])
            print(f"Retrieval only, {out['cases']} {out['split']} cases with gold sources (no model, no judge)\n")
            print(f"{'retriever':<10} {'hit@5':>6} {'MRR':>6}  name")
            for n, s in out["summary"].items():
                print(f"{n:<10} {s['hit_at_5']:>6} {s['mrr']:>6}  {s['retriever']}")
            print(f"\n{'hit@5 by':<24} " + " ".join(f"{n:>7}" for n in names))
            for cat, hits in out["by_category"].items():
                print(f"{cat:<24} " + " ".join(f"{hits[n]:>7}" for n in names))
            print("\nRank of the first gold source (- = missed in top 5):")
            print(f"{'case':<6} {'category':<13} " + " ".join(f"{n:>7}" for n in names))
            for r in out["rows"]:
                print(f"{r['case_id']:<6} {r['category']:<13} " + " ".join(f"{(r[n]['rank'] or '-'):>7}" for n in names))
    elif args.cmd == "sweep":
        from pathlib import Path
        from .calibrate import sweep
        run_dir = Path(args.run_dir) if Path(args.run_dir).exists() else config.RUNS_DIR / args.run_dir
        out = sweep(run_dir, tuple(float(x) for x in args.thresholds.split(",")), args.approach)
        if args.json:
            print(json.dumps(out, indent=2))
        else:
            print(f"Risk-coverage for {out['run']} ({out['approach']}, {out['cases']} cases), replayed with no model calls\n")
            print(f"{'threshold':>9} {'coverage':>9} {'halluc.':>8} {'ans.wrong':>10} {'answered':>9}")
            for r in out["rows"]:
                print(f"{r['threshold']:>9} {str(r['coverage']):>9} {str(r['hallucination_rate']):>8} "
                      f"{str(r['answered_wrong']):>10} {r['answered']:>9}")
            print("\ncoverage = answered share of answerable cases; halluc. = answered share of should-decline cases;\n"
                  "ans.wrong = answered answerable cases the judge scored 3 or less.")
    elif args.cmd == "verifier":
        from .calibrate import verifier_eval
        from .llm import get_llm
        out = verifier_eval(llm=get_llm() if args.llm else None)
        if args.json:
            print(json.dumps(out, indent=2))
        else:
            print(f"Claim checker on {out['items']} labelled claims ({out['supported']} supported), threshold {out['threshold']}\n")
            for name, sc in out["scorers"].items():
                print(f"{name}: AUROC {sc['auroc']}  accuracy {sc['accuracy']}")
                print("  by kind: " + ", ".join(f"{k} {v}" for k, v in sc["accuracy_by_kind"].items()))
                print(f"  false accepts: {', '.join(sc['false_accepts']) or 'none'}")
                print(f"  false rejects: {', '.join(sc['false_rejects']) or 'none'}")
    elif args.cmd == "freeze":
        from .governance import freeze_test
        print(json.dumps(freeze_test(args.by), indent=2))
    elif args.cmd == "labels":
        out = config.RUNS_DIR / args.run_id / "sme_labels_todo.csv"
        rows = [json.loads(x) for x in (config.RUNS_DIR / args.run_id / "cases.jsonl").read_text().splitlines()]
        with open(out, "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["case_id", "approach", "question", "answer", "risk", "labeler"])
            for row in rows:
                w.writerow([row["case_id"], row["approach"], row["question"], row["raw_answer"], "", ""])
        print(f"Wrote {out.relative_to(config.ROOT)}. Fill 'risk' (Low/Medium/High) without looking at the judge, "
              f"then append the rows to evals/human_labels.csv.")
    elif args.cmd == "approve":
        from .governance import approve
        print(json.dumps(approve(args.run_id, args.approach, args.by, args.role, args.note), indent=2))
    elif args.cmd == "release":
        from .service import Service
        out = Service().release(args.run_id, args.approach)
        print(json.dumps(out, indent=2))
        return 0 if out["decision"] == "ship" else 1
    elif args.cmd == "serve":
        from .api import serve
        server = serve(port=args.port)
        print(f"Resolver Lab   http://127.0.0.1:{args.port}/\nDecision API   http://127.0.0.1:{args.port}/v1/resolve   (Ctrl+C to stop)", file=sys.stderr)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    elif args.cmd == "mcp":
        from .mcp_server import main as mcp_main
        mcp_main()
    return 0


if __name__ == "__main__":
    sys.exit(main())
