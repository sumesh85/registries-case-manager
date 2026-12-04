"""Payments replays for the agent eval: read `evals/replays.yaml`, and for each runnable entry open its case the
way production would (the check's detector over the fixture) in a fresh case store.

Replays that can't run (no curated fixture, no detector for the check, or the detector opens no case) are
returned with the reason, never invented.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import yaml

from core.cases import CaseStore
from core.detectors import run_detector
from core.grading import Expectation
from core.knowledge import Bundle
from payments.detectors import DETECTORS
from payments.sources import FixtureSource

EVALS = Path("domains/payments/evals")


@dataclass
class ReplayCase:
    case_id: int
    bundle: Bundle
    server_command: list[str]
    case_store: Path


@dataclass
class Replay:
    ref: str
    expected: Expectation
    fixture: Path | None
    skip: str | None = None  # why it can't run

    def prepare(self, repo: Path, bundle: Bundle, workdir: Path) -> ReplayCase | str:
        """A case store with the replay's case opened by its detector, or the reason it can't be opened."""
        assert self.fixture is not None
        data = json.loads(self.fixture.read_text(encoding="utf-8"))
        source = FixtureSource(self.fixture)
        result = run_detector(DETECTORS[self.expected.check], bundle, source, datetime.fromisoformat(data["as_of"]),
                              {"files": [f["key"] for f in data["files"]]})
        db = workdir / "cases.db"
        store = CaseStore(db)
        store.record(result)
        cases = store.list_cases("payments", check_id=self.expected.check)
        store.close()
        if not cases:
            return f"the {self.expected.check} detector opens no case on this fixture"
        command = [sys.executable, "-m", "payments.mcp_server", "--case-store", str(db), "--fixture",
                   str(self.fixture), "--caller", "agent-eval"]
        return ReplayCase(case_id=cases[0]["id"], bundle=bundle, server_command=command, case_store=db)


def load_replays(repo: Path) -> list[Replay]:
    entries = yaml.safe_load((repo / EVALS / "replays.yaml").read_text(encoding="utf-8"))["replays"]
    replays = []
    for e in entries:
        expected = Expectation(check=e["check"], expect_cause=e.get("expect_cause"),
                               allowed_actions=e.get("allowed_actions", []))
        fixture = repo / EVALS / e["fixture"] if e.get("fixture") else None
        skip = None
        if e["check"] not in DETECTORS:
            skip = f"no detector for {e['check']} yet"
        elif fixture is None:
            skip = "no curated evidence (fixture) for this replay"
        elif not expected.expect_cause:
            skip = "no expected cause recorded"
        replays.append(Replay(ref=e["ref"], expected=expected, fixture=fixture, skip=skip))
    return replays
