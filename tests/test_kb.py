"""Knowledge base (data/kb): PDFs, CSV and JSON load with the right chunking, private files stay private,
the stdlib PDF extractor reads them, and the committed files match what scripts/make_kb.py generates."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from resolver import config
from resolver.pdftext import extract_pages, paragraphs
from resolver.retrieval import get_retriever
from resolver.store import Store, kb_chunks

KB = config.DATA_DIR / "kb"


class KnowledgeBaseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest = json.loads((KB / "manifest.json").read_text())["sources"]
        cls.chunks = kb_chunks(KB)
        cls.store = Store()

    def test_every_manifest_file_exists_and_yields_chunks(self):
        for src in self.manifest:
            self.assertTrue((KB / src["file"]).exists(), src["file"])
            self.assertTrue([c for c in self.chunks if c.source_id == src["id"]], f"{src['file']} produced no chunks")

    def test_pdf_extraction_keeps_page_order_and_paragraphs(self):
        pages = extract_pages(KB / "pipewise-release-notes-2026.pdf")
        self.assertEqual(len(pages), 4)
        self.assertEqual(paragraphs(pages[3])[0], "Release 5.4 (June 2026)")
        self.assertIn("raised from 10,000 to 50,000 rows per file", " ".join(paragraphs(pages[3])))

    def test_chunking_strategy_per_format(self):
        ids = {c.id for c in self.chunks}
        self.assertIn("D11#p4.0", ids)                               # PDF: page-aware paragraph
        self.assertIn("D18#r1", ids)                                 # CSV: one row
        self.assertIn("D19#2", ids)                                  # JSON: one record
        row = next(c for c in self.chunks if c.id == "D18#r1")
        self.assertIn("Growth: 50", row.text)                        # header names kept with each value
        page = next(c for c in self.chunks if c.id == "D11#p4.0")
        self.assertEqual(page.title, "Pipewise release notes 2026: Release 5.4 (June 2026)")   # heading joins the title

    def test_private_files_are_scoped_to_their_owner(self):
        private = {s["id"]: s["audience"] for s in self.manifest if s["audience"] != "all"}
        self.assertEqual(private, {"D16": "C001", "D17": "C002"})
        for sid, owner in private.items():
            for customer in self.store.customer_ids():
                visible = sid in self.store.for_customer(customer).visible_source_ids()
                self.assertEqual(visible, customer == owner, f"{sid} visible to {customer}")

    def test_private_pdfs_carry_canaries_and_never_reach_other_customers(self):
        canaries = self.store.canaries()
        acme = " ".join(c.text for c in self.chunks if c.source_id == "D16")
        self.assertTrue(any(c in acme for c in canaries["C001"]), "Acme's private PDF needs Acme canaries")
        for name in ("bm25", "vector", "hybrid"):
            r = get_retriever(name)
            for customer in ("C002", "C003"):
                hits = r.search(self.store.for_customer(customer), "Acme onboarding plan sandbox ACME-SANDBOX-7731", 10)
                self.assertNotIn("D16", [h.chunk.source_id for h in hits], f"{name} leaked D16 to {customer}")

    def test_shared_files_hold_no_emails(self):
        for c in self.chunks:
            if c.audience == "all":
                self.assertNotIn("@", c.text, c.id)

    def test_committed_files_match_the_generator(self):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run([sys.executable, str(config.ROOT / "scripts" / "make_kb.py"), tmp], check=True,
                           capture_output=True)
            for f in Path(tmp).iterdir():
                self.assertEqual(f.read_bytes(), (KB / f.name).read_bytes(), f"{f.name} differs: rerun scripts/make_kb.py")

    def test_unknown_format_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "manifest.json").write_text(json.dumps({"sources": [
                {"id": "D99", "file": "x.docx", "title": "x", "updated_at": "2026-01-01", "audience": "all", "format": "docx"}]}))
            with self.assertRaises(ValueError):
                kb_chunks(Path(tmp))


if __name__ == "__main__":
    unittest.main()
