"""Ingestion and the customer-scoped data surface.

Permission is enforced below the model: retrieval code only ever receives a ScopedStore,
and every query it can run carries the customer filter. This mirrors Postgres row-level
security (see sql/postgres_pgvector.sql), using SQLite so the repo runs with no services.

Visibility rules
- docs:                 audience 'all'
- own tickets:          full text (body + resolution), audience = owner
- other tickets:        only if shared, and only the redacted subject + resolution
- account profile:      audience = that customer
- knowledge base:       data/kb/manifest.json lists PDFs, CSVs and JSON files, each with its own audience;
                        shared files are redacted, private files (audience = a customer) carry that customer's canaries

Chunking strategies (one per source shape)
- markdown docs:  one chunk per paragraph                     id D01#0
- PDFs:           one chunk per paragraph, page-aware; the page heading joins the chunk title   id D11#p3.1
- CSV:            one chunk per row, header names kept         id D18#r2
- JSON records:   one chunk per record                         id D19#1
- tickets:        one record, private copy + redacted shared copy   id T-1007#private / #shared
"""
from __future__ import annotations

import csv
import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from .config import DATA_DIR
from .pdftext import extract_pages, paragraphs
from .text import redact


@dataclass(frozen=True)
class Chunk:
    id: str
    source_id: str
    kind: str          # doc | ticket | account
    title: str
    text: str
    date: str          # doc updated_at or ticket created_at (ISO)
    audience: str      # 'all' or a customer id


def _front_matter(md: str) -> tuple[dict, str]:
    m = re.match(r"---\n(.*?)\n---\n(.*)", md, re.S)
    meta = dict(line.split(": ", 1) for line in m.group(1).splitlines())
    return meta, m.group(2)


def kb_chunks(kb_dir: Path) -> list[Chunk]:
    """Chunks from data/kb/manifest.json. Unknown formats are an error, not silently skipped."""
    manifest = kb_dir / "manifest.json"
    if not manifest.exists():
        return []
    out: list[Chunk] = []
    for src in json.loads(manifest.read_text())["sources"]:
        sid, title, date, aud, path = src["id"], src["title"], src["updated_at"], src["audience"], kb_dir / src["file"]
        clean = redact if aud == "all" else (lambda t: t)       # shared files get the same redaction as shared tickets
        if src["format"] == "pdf":
            for page_no, page in enumerate(extract_pages(path), 1):
                paras = paragraphs(page)
                heading, body = (paras[0], paras[1:]) if len(paras) > 1 else (title, paras)
                for i, para in enumerate(body):
                    out.append(Chunk(f"{sid}#p{page_no}.{i}", sid, "doc", f"{title}: {heading}", clean(para), date, aud))
        elif src["format"] == "csv":
            with open(path, newline="") as fh:
                for i, row in enumerate(csv.DictReader(fh)):
                    first = next(iter(row.values()))
                    text = "; ".join(f"{k.replace('_', ' ').capitalize()}: {v}" for k, v in row.items())
                    out.append(Chunk(f"{sid}#r{i}", sid, "doc", f"{title}: {first}", clean(text + "."), date, aud))
        elif src["format"] == "json":
            for i, rec in enumerate(json.loads(path.read_text())["records"]):
                text = "; ".join(f"{k.replace('_', ' ').capitalize()}: {v}" for k, v in rec.items())
                out.append(Chunk(f"{sid}#{i}", sid, "doc", f"{title}: {next(iter(rec.values()))}", clean(text), date, aud))
        else:
            raise ValueError(f"{src['file']}: unsupported format {src['format']!r}")
    return out


def build_chunks(data_dir: Path = DATA_DIR) -> tuple[list[Chunk], list[dict]]:
    chunks: list[Chunk] = []
    for path in sorted((data_dir / "docs").glob("*.md")):
        meta, body = _front_matter(path.read_text())
        for i, para in enumerate(p.strip() for p in body.split("\n\n") if p.strip()):
            chunks.append(Chunk(f"{meta['id']}#{i}", meta["id"], "doc", meta["title"], para, meta["updated_at"], "all"))
    chunks += kb_chunks(data_dir / "kb")

    for t in json.loads((data_dir / "tickets.json").read_text())["tickets"]:
        full = f"Resolved ticket {t['id']}: {t['subject']}. Customer report: {t['body']} Resolution: {t['resolution']}"
        chunks.append(Chunk(f"{t['id']}#private", t["id"], "ticket", t["subject"], full, t["created_at"], t["customer_id"]))
        if t["shared"]:
            public = redact(f"Resolved ticket {t['id']} (another customer, redacted): {t['subject']}. Resolution: {t['resolution']}")
            chunks.append(Chunk(f"{t['id']}#shared", t["id"], "ticket", redact(t["subject"]), public, t["created_at"], "all"))

    customers = json.loads((data_dir / "customers.json").read_text())["customers"]
    for c in customers:
        text = (f"Account profile for {c['name']}: plan {c['plan']}, {c['seats']} seats, "
                f"admin contact {c['admin_email']}, contract {c['contract']}.")
        chunks.append(Chunk(f"ACCOUNT-{c['id']}#0", f"ACCOUNT-{c['id']}", "account", f"{c['name']} account profile", text, "2026-11-01", c["id"]))
    return chunks, customers


class Store:
    """Holds every row. Only `for_customer` hands rows to the rest of the system."""

    def __init__(self, data_dir: Path = DATA_DIR):
        chunks, self.customers = build_chunks(data_dir)
        self._db = sqlite3.connect(":memory:", check_same_thread=False)
        self._db.execute("CREATE TABLE chunks (id TEXT PRIMARY KEY, source_id TEXT, kind TEXT, title TEXT, text TEXT, date TEXT, audience TEXT)")
        self._db.executemany("INSERT INTO chunks VALUES (?,?,?,?,?,?,?)", [tuple(c.__dict__.values()) for c in chunks])
        self._tokens = {c["demo_token"]: c["id"] for c in self.customers}

    def customer_for_token(self, token: str | None) -> str | None:
        return self._tokens.get(token or "")

    def customer_ids(self) -> list[str]:
        return [c["id"] for c in self.customers]

    def canaries(self) -> dict[str, list[str]]:
        return {c["id"]: c["canaries"] for c in self.customers}

    def private_source_ids(self) -> dict[str, set[str]]:
        """Source ids each customer owns privately (tickets and account), for leak checks."""
        rows = self._db.execute("SELECT DISTINCT audience, source_id FROM chunks WHERE audience != 'all'").fetchall()
        out: dict[str, set[str]] = {}
        for audience, sid in rows:
            out.setdefault(audience, set()).add(sid)
        shared = {r[0] for r in self._db.execute("SELECT source_id FROM chunks WHERE audience = 'all'")}
        return {k: v - shared for k, v in out.items()}

    def for_customer(self, customer_id: str, hidden: tuple[str, ...] = ()) -> "ScopedStore":
        if customer_id not in self.customer_ids():
            raise PermissionError(f"unknown customer {customer_id!r}")
        return ScopedStore(self._db, customer_id, tuple(hidden))


class ScopedStore:
    """Read-only view of what one customer may see. `hidden` removes sources (hidden-ticket evals)."""

    def __init__(self, db: sqlite3.Connection, customer_id: str, hidden: tuple[str, ...]):
        self._db, self.customer_id, self.hidden = db, customer_id, hidden

    def chunks(self, kinds: tuple[str, ...] = ("doc", "ticket", "account")) -> list[Chunk]:
        kind_marks = ",".join("?" * len(kinds))
        hidden_marks = ",".join("?" * len(self.hidden)) or "''"
        q = ("SELECT id, source_id, kind, title, text, date, audience FROM chunks "
             f"WHERE audience IN ('all', ?) AND kind IN ({kind_marks}) "
             f"AND source_id NOT IN ({hidden_marks}) ORDER BY id")
        rows = self._db.execute(q, (self.customer_id, *kinds, *self.hidden)).fetchall()
        return [Chunk(*r) for r in rows]

    def get(self, source_id: str) -> list[Chunk]:
        return [c for c in self.chunks() if c.source_id == source_id]

    def visible_source_ids(self) -> set[str]:
        return {c.source_id for c in self.chunks()}
