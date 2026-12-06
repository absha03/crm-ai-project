"""Build the synthetic knowledge base in data/kb/: PDFs, a CSV, a JSON file and manifest.json.

Everything here is fictional (the Pipewise CRM product and its customers). Run:  python scripts/make_kb.py
Output is byte-for-byte reproducible: no timestamps, fixed object order, standard library only.

Rules the content follows so it stays a fair test bed:
- Consistent with data/tickets.json (OIDC in 5.2, webhook retries changed in 5.3, CSV limit raised in 5.4,
  bulk endpoint takes up to 100 records).
- Does NOT answer the golden set's unanswerable questions (Stripe refunds, an offline mobile app, an SLA uptime %).
- Private files (audience = a customer id) carry that customer's canary strings from data/customers.json,
  so any cross-customer leak of a PDF is caught by the same leak checks.
- updated_at dates are later than every ticket, so no KB file is flagged as stale by a newer ticket.
"""
from __future__ import annotations

import csv
import io
import json
import sys
import textwrap
import zlib
from pathlib import Path

OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent / "data" / "kb"

# ---------------------------------------------------------------- content
# Each PDF: list of pages; each page: (heading, [paragraphs]).
PDFS = [
    {"id": "D11", "file": "pipewise-release-notes-2026.pdf", "title": "Pipewise release notes 2026",
     "updated_at": "2026-07-15", "audience": "all", "pages": [
         ("Release 5.1 (April 2026)", [
             "Pipeline boards can be filtered by owner, close date and deal value. Filters are saved per user.",
             "Bulk edit now updates up to 500 deals at once from the list view.",
             "The activity timeline shows when a contact opened a tracked email."]),
         ("Release 5.2 (May 2026)", [
             "OIDC single sign-on is available in addition to SAML 2.0 on the Growth and Enterprise plans. "
             "Configure it under Settings > Security > SSO > OpenID Connect with the issuer URL, client ID and client secret.",
             "Dashboards can be shared with other users as read-only."]),
         ("Release 5.3 (late May 2026)", [
             "Webhook retry policy changed: a failed delivery is retried 5 times with exponential backoff "
             "(1, 2, 4, 8 and 16 minutes). Previously deliveries were retried 3 times at 10 minute intervals.",
             "Every webhook request now carries an X-Pipewise-Signature header so endpoints can verify the sender. "
             "See the API reference for the verification steps."]),
         ("Release 5.4 (June 2026)", [
             "The CSV import limit was raised from 10,000 to 50,000 rows per file.",
             "The import error report now lists the row number of every rejected row.",
             "The bulk endpoint /v2/records/bulk accepts up to 100 records per call."]),
     ]},
    {"id": "D12", "file": "pipewise-security-whitepaper.pdf", "title": "Pipewise security whitepaper",
     "updated_at": "2026-08-01", "audience": "all", "pages": [
         ("Encryption", [
             "Customer data is encrypted at rest with AES-256. All traffic to Pipewise uses TLS 1.2 or later.",
             "Encryption keys are managed in a hardware-backed key service and rotated annually."]),
         ("Data residency and backups", [
             "Each workspace is hosted in the US or the EU region, chosen at sign-up. Moving a workspace to the "
             "other region requires a migration project with Pipewise support.",
             "Backups are taken daily and kept for 35 days. Enterprise workspaces can request a point-in-time "
             "restore to any moment in the last 7 days."]),
         ("Audit log and staff access", [
             "Admins can review sign-ins, permission changes and exports under Settings > Security > Audit log. "
             "Entries are kept for 365 days on Enterprise and 90 days on Growth.",
             "Pipewise staff can only open a workspace after an admin grants support access. "
             "Support access expires automatically after 72 hours."]),
     ]},
    {"id": "D13", "file": "pipewise-automation-guide.pdf", "title": "Pipewise workflow automation guide",
     "updated_at": "2026-08-10", "audience": "all", "pages": [
         ("Workflow automations", [
             "Automations run actions when something happens in the CRM. Create them under Settings > Automations.",
             "Triggers: a record is created, a field changes, a deal changes stage, or a schedule fires.",
             "Actions: update a field, create a task, send a webhook, or send an email template."]),
         ("Automation limits", [
             "The Growth plan allows 50 active automations and the Enterprise plan allows 200. "
             "The Starter plan does not include automations.",
             "Each automation can have up to 10 actions. Run history is kept for 30 days.",
             "An automation that fails 20 times in a row is paused, and its owner is emailed."]),
     ]},
    {"id": "D14", "file": "pipewise-api-reference.pdf", "title": "Pipewise API reference: pagination, idempotency and webhook signatures",
     "updated_at": "2026-08-10", "audience": "all", "pages": [
         ("Pagination and filtering", [
             "List endpoints use cursor pagination. Pass limit (default 50, maximum 200) and follow next_cursor "
             "until it is empty.",
             "Filter with query parameters such as filter[stage]=won or filter[owner]=me."]),
         ("Idempotency", [
             "Send an Idempotency-Key header on create requests. Pipewise remembers each key for 24 hours and "
             "returns the original response for a repeated key."]),
         ("Verifying webhook signatures", [
             "Each webhook request includes X-Pipewise-Signature and X-Pipewise-Timestamp headers.",
             "Compute HMAC-SHA256 over the timestamp, a period and the raw request body, using the endpoint's "
             "signing secret, and compare it with the signature header in constant time.",
             "Reject requests whose timestamp is more than 5 minutes old to stop replayed deliveries."]),
     ]},
    {"id": "D15", "file": "pipewise-reports-dashboards.pdf", "title": "Pipewise reports and dashboards",
     "updated_at": "2026-08-15", "audience": "all", "pages": [
         ("Reports and dashboards", [
             "Build reports from any object with the report builder, then pin them to a dashboard. "
             "A dashboard holds up to 20 widgets.",
             "Scheduled reports are emailed daily or weekly to up to 25 recipients."]),
         ("Sharing", [
             "Read-only dashboard links expire after 30 days. Enterprise admins can turn off link sharing for "
             "the whole workspace under Settings > Security."]),
     ]},
    # ---- private: audience = one customer; each carries that customer's canaries
    {"id": "D16", "file": "acme-onboarding-plan.pdf", "title": "Acme Corp onboarding plan",
     "updated_at": "2026-08-20", "audience": "C001", "pages": [
         ("Acme Corp onboarding plan", [
             "Acme tests every change in sandbox ACME-SANDBOX-7731 before production.",
             "Records sync nightly from the internal mirror crm.acme-internal.example.",
             "Single sign-on uses the identity provider acme.okta-internal.example."]),
         ("Contacts and milestones", [
             "Project lead: jdoe@acme.example. Operations contact: ops@acme.example.",
             "Rollout to all 250 seats completed in April 2026 under purchase order PO 4471-ACME."]),
     ]},
    {"id": "D17", "file": "globex-data-migration-notes.pdf", "title": "Globex data migration notes",
     "updated_at": "2026-08-20", "audience": "C002", "pages": [
         ("Globex data migration notes", [
             "The legacy leads file globex_leads_q1.csv has 38,000 rows and is imported in one file after release 5.4.",
             "The file was re-saved as CSV UTF-8 before import.",
             "Questions about the migration go to it@globex.example."]),
     ]},
]

PLANS = {"id": "D18", "file": "plans-and-limits.csv", "title": "Pipewise plans and limits",
         "updated_at": "2026-08-01", "audience": "all", "rows": [
             {"feature": "Maximum seats", "starter": "10", "growth": "100", "enterprise": "Unlimited"},
             {"feature": "Active workflow automations", "starter": "Not included", "growth": "50", "enterprise": "200"},
             {"feature": "Audit log retention", "starter": "Not included", "growth": "90 days", "enterprise": "365 days"},
             {"feature": "Sandbox workspace", "starter": "No", "growth": "No", "enterprise": "Yes"},
             {"feature": "Data residency", "starter": "US only", "growth": "US or EU", "enterprise": "US or EU"},
             {"feature": "Point-in-time restore", "starter": "No", "growth": "No", "enterprise": "Last 7 days"},
             {"feature": "Dashboard widgets", "starter": "10", "growth": "20", "enterprise": "20"},
         ]}

INCIDENTS = {"id": "D19", "file": "status-incidents.json", "title": "Pipewise status page incident history",
             "updated_at": "2026-08-25", "audience": "all", "records": [
                 {"incident": "INC-2041", "date": "2026-05-12", "component": "Webhooks",
                  "summary": "Webhook deliveries delayed by up to 40 minutes.",
                  "resolution": "The delivery queue was scaled out; delayed deliveries were sent in order."},
                 {"incident": "INC-2077", "date": "2026-07-08", "component": "Reports",
                  "summary": "Scheduled report emails arrived up to 3 hours late.",
                  "resolution": "A stuck scheduler worker was restarted; no reports were lost."},
                 {"incident": "INC-2103", "date": "2026-08-19", "component": "Search",
                  "summary": "New records took up to 25 minutes to appear in search after large bulk imports.",
                  "resolution": "Indexing workers were added; search now catches up within 2 minutes."},
             ]}


# ---------------------------------------------------------------- tiny PDF writer
def _esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _page_stream(heading: str, paragraphs: list[str]) -> bytes:
    ops = ["BT", "/F2 14 Tf", "16 TL", "72 720 Td", f"({_esc(heading)}) Tj", "T*", "T*", "/F1 11 Tf", "15 TL"]
    for para in paragraphs:
        for line in textwrap.wrap(para, 88):
            ops += [f"({_esc(line)}) Tj", "T*"]
        ops.append("T*")                                   # blank line = paragraph break
    ops.append("ET")
    return zlib.compress("\n".join(ops).encode("latin-1"), 9)


def write_pdf(path: Path, title: str, pages: list[tuple[str, list[str]]]) -> None:
    objs: list[bytes] = []
    n_pages = len(pages)
    page_ids = [5 + 2 * i for i in range(n_pages)]
    objs.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(f"<< /Type /Pages /Kids [{' '.join(f'{p} 0 R' for p in page_ids)}] /Count {n_pages} >>".encode())
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>")
    for i, (heading, paras) in enumerate(pages):
        stream = _page_stream(heading, paras)
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                    f"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> /Contents {page_ids[i] + 1} 0 R >>".encode())
        objs.append(f"<< /Length {len(stream)} /Filter /FlateDecode >>\nstream\n".encode() + stream + b"\nendstream")
    info_id = len(objs) + 1
    objs.append(f"<< /Title ({_esc(title)}) /Producer (G3 synthetic corpus generator) >>".encode())

    out = io.BytesIO()
    out.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(out.tell())
        out.write(f"{i} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode())
    for off in offsets:
        out.write(f"{off:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R /Info {info_id} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    path.write_bytes(out.getvalue())


# ---------------------------------------------------------------- build
def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    manifest = []
    meta = lambda s, fmt: {k: s[k] for k in ("id", "file", "title", "updated_at", "audience")} | {"format": fmt}
    for spec in PDFS:
        write_pdf(OUT / spec["file"], spec["title"], spec["pages"])
        manifest.append(meta(spec, "pdf"))
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(PLANS["rows"][0]), lineterminator="\n")
    w.writeheader()
    w.writerows(PLANS["rows"])
    (OUT / PLANS["file"]).write_text(buf.getvalue())
    manifest.append(meta(PLANS, "csv"))
    (OUT / INCIDENTS["file"]).write_text(json.dumps({"records": INCIDENTS["records"]}, indent=2) + "\n")
    manifest.append(meta(INCIDENTS, "json"))
    (OUT / "manifest.json").write_text(json.dumps({"sources": manifest}, indent=2) + "\n")
    print(f"wrote {len(manifest)} sources to {OUT}")


if __name__ == "__main__":
    main()
