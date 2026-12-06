"""Point every writable path at a temp folder so tests never touch runs/, governance/ or evals/."""
import shutil
import tempfile
import unittest
from pathlib import Path

from resolver import config


class TempPaths(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        shutil.copy(config.GOLDEN_PATH, self.tmp / "golden.jsonl")
        self._saved = {k: getattr(config, k) for k in ("RUNS_DIR", "AUDIT_PATH", "TRACE_PATH", "HANDOFF_PATH", "TEST_LOCK_PATH", "APPROVALS_PATH", "GOLDEN_PATH", "HUMAN_LABELS_PATH")}
        config.RUNS_DIR = self.tmp / "runs"
        config.AUDIT_PATH = self.tmp / "runs" / "audit.jsonl"
        config.TRACE_PATH = self.tmp / "runs" / "traces.jsonl"
        config.HANDOFF_PATH = self.tmp / "runs" / "handoffs.jsonl"
        config.TEST_LOCK_PATH = self.tmp / "test.lock.json"
        config.APPROVALS_PATH = self.tmp / "approvals.jsonl"
        config.GOLDEN_PATH = self.tmp / "golden.jsonl"
        config.HUMAN_LABELS_PATH = self.tmp / "human_labels.csv"

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(config, k, v)
        shutil.rmtree(self.tmp, ignore_errors=True)
