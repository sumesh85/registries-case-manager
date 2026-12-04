"""Deterministic grading of one agent run against a replay's expectations, and pass^k over k runs.

A run passes when: a record was accepted (so it passed the schema and citation checks, within budget), the
diagnosis matches the expected cause, and every proposed action is in the replay's allowed set. No model
grades anything here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from core.reasoning import KNOWN

NO_ANOMALY = "no-anomaly"


@dataclass
class Expectation:
    check: str
    expect_cause: str | None = None  # a cause ID of the check, or NO_ANOMALY
    allowed_actions: list[str] = field(default_factory=list)


@dataclass
class Grade:
    passed: bool
    failures: list[str]


def grade(status: str, record: dict[str, Any] | None, reason: str | None, expected: Expectation) -> Grade:
    failures: list[str] = []
    if status != "accepted" or record is None:
        return Grade(False, [f"no accepted record ({status}: {reason})"])
    diagnosis = next((d for d in record["diagnoses"] if d["check_id"] == expected.check), None)
    if diagnosis is None:
        failures.append(f"no diagnosis for {expected.check}")
    elif expected.expect_cause == NO_ANOMALY:
        if diagnosis["kind"] == KNOWN:
            failures.append(f"expected no anomaly, got cause {diagnosis['cause_id']}")
    elif (diagnosis["kind"], diagnosis["cause_id"]) != (KNOWN, expected.expect_cause):
        failures.append(f"expected cause {expected.expect_cause}, got {diagnosis['kind']} {diagnosis['cause_id']}")
    outside = [a["action_id"] for a in record["proposed_actions"] if a["action_id"] not in expected.allowed_actions]
    if outside:
        failures.append(f"proposed actions outside the allowed set: {outside}")
    return Grade(not failures, failures)


def pass_k(grades: list[Grade]) -> bool:
    """A replay passes only if every one of its k runs passed."""
    return bool(grades) and all(g.passed for g in grades)
