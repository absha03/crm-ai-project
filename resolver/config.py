"""Paths and settings. Everything is overridable with environment variables."""
import os
import tomllib
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("RESOLVER_DATA_DIR", ROOT / "data"))
EVALS_DIR = Path(os.environ.get("RESOLVER_EVALS_DIR", ROOT / "evals"))
GOV_DIR = Path(os.environ.get("RESOLVER_GOV_DIR", ROOT / "governance"))
RUNS_DIR = Path(os.environ.get("RESOLVER_RUNS_DIR", ROOT / "runs"))

GOLDEN_PATH = EVALS_DIR / "golden.jsonl"
TEST_LOCK_PATH = EVALS_DIR / "test.lock.json"
HUMAN_LABELS_PATH = EVALS_DIR / "human_labels.csv"
POLICY_PATH = GOV_DIR / "policy.toml"
APPROVALS_PATH = GOV_DIR / "approvals.jsonl"
AUDIT_PATH = RUNS_DIR / "audit.jsonl"
TRACE_PATH = RUNS_DIR / "traces.jsonl"
HANDOFF_PATH = RUNS_DIR / "handoffs.jsonl"     # escalations waiting for a support agent (internal)
CLAIM_CHECKS_PATH = EVALS_DIR / "claim_checks.jsonl"


@lru_cache(maxsize=1)
def policy() -> dict:
    with open(POLICY_PATH, "rb") as f:
        return tomllib.load(f)


def runtime(key: str):
    return policy()["runtime"][key]
