"""Readable terminal output for `python -m resolver ask` (colour only on a TTY, and never when NO_COLOR is set)."""
from __future__ import annotations

import os
import re
import sys
import textwrap

from .text import CITATION

_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
_CODES = {"bold": "1", "dim": "2", "green": "32", "yellow": "33", "red": "31", "blue": "34", "magenta": "35", "cyan": "36"}
DECISION_COLOR = {"answer": "green", "abstain": "blue", "escalate": "red"}
RISK_COLOR = {"Low": "green", "Medium": "yellow", "High": "red"}


def c(text: str, *styles: str) -> str:
    if not _COLOR or not styles:
        return text
    return "\033[" + ";".join(_CODES[s] for s in styles) + "m" + text + "\033[0m"


def _step(s: dict) -> str:
    a, name = s["attributes"], s["name"]
    detail = {
        "retrieve": lambda: f"{len(a.get('sources', []))} sources" + (" (rewritten query)" if a.get("rewritten") else ""),
        "grade": lambda: f"{len(a.get('relevant', []))} relevant",
        "stale_check": lambda: f"{a.get('flags', 0)} conflict(s)",
        "verify": lambda: f"{a.get('unsupported', 0)} unsupported",
        "decide": lambda: f"{a.get('decision')} / {a.get('risk')}",
        "generate": lambda: "declined" if a.get("abstained") else "drafted",
    }.get(name, lambda: "")()
    hot = (name == "stale_check" and a.get("flags")) or (name == "verify" and a.get("unsupported"))
    label = c(f"{name:<11}", "yellow" if hot else "cyan")
    ms = c("%7.2f ms" % s["duration_ms"], "dim")
    return f"  {label} {detail:<28} {ms}"


def render_one(approach: str, out: dict, width: int = 88) -> str:
    title = {"A": "Approach A · vanilla RAG", "B": "Approach B · corrective RAG"}[approach]
    decision = c(f" {out['decision'].upper()} ", "bold", DECISION_COLOR.get(out["decision"], "bold"))
    risk = c(f"risk {out['risk']}", RISK_COLOR.get(out["risk"], "dim"))
    lines = [c(title, "bold") + f"   {decision}  {risk}  {c(str(out['latency_ms']) + ' ms', 'dim')}", ""]
    answer = textwrap.fill(out["answer"], width=width, initial_indent="  ", subsequent_indent="  ")
    lines.append(re.sub(CITATION.pattern, lambda m: c(m.group(0), "magenta"), answer))
    for f in out["stale_flags"]:
        lines.append(c(f"  ⚠ doc {f['doc']} ({f['doc_date']}) is contradicted by {f['ticket']} ({f['ticket_date']}); flagged for review", "yellow"))
    if out["reasons"]:
        lines.append(c("  why: " + "; ".join(out["reasons"]), "dim"))
    ex = out.get("explain")
    if ex:
        lines += ["", c("  pipeline trace", "bold")] + [_step(s) for s in ex["spans"]]
        cited = set(out["citations"])
        lines += ["", c("  evidence (only what this customer may see)", "bold")]
        for h in ex["retrieved"]:
            mark = c(" ← cited", "green") if h["source_id"] in cited else ""
            kind = c(f"{h['kind']:<7}", "dim")
            lines.append(f"  {kind} {h['source_id']:<13} {h['score']:>6.3f}  {h['title'][:44]}{mark}")
    lines.append(c(f"  trace_id {out['trace_id']}", "dim"))
    return "\n".join(lines)


def render(outs: dict[str, dict], customer_name: str, model: str) -> str:
    head = c(f"asking as {customer_name}", "bold") + c(f"  ·  model {model}", "dim")
    body = ("\n\n" + c("─" * 88, "dim") + "\n\n").join(render_one(a, o) for a, o in outs.items())
    tip = c("\ntip: --approach AB compares both · make serve opens the Resolver Lab at http://127.0.0.1:8000/", "dim")
    return f"{head}\n\n{body}\n{tip}"
