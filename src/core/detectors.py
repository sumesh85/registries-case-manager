"""Detectors: plain code, one per check. No model.

A domain pack defines each detector as two functions:
  candidates(ctx)        -> the entities to look at (never "everything")
  inspect(ctx, entity)   -> the evidence it saw when the check fails, else None

Detectors only detect. Diagnosing the cause is the agent's job, with the topic and the MCP tools. The runtime
refuses a detector whose check isn't in the bundle, and turns an unreadable source into a data-quality finding
instead of guessing.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from core.knowledge import Bundle


class SourceUnavailable(Exception):
    """A source couldn't be read for an entity; the run records a data-quality finding instead of guessing."""

    def __init__(self, source: str, detail: str = ""):
        super().__init__(f"{source} unavailable{': ' + detail if detail else ''}")
        self.source = source


class DetectorRefused(Exception):
    pass


@dataclass
class RunContext:
    """What a detector sees: the domain's read-only source, the new input that triggered the run, and the check."""

    source: Any
    as_of: datetime
    check: Mapping[str, Any]
    new_input: Mapping[str, Any] = field(default_factory=dict)  # e.g. {"files": [...]} for a file trigger


@dataclass(frozen=True)
class Detector:
    check_id: str
    candidates: Callable[[RunContext], Iterable[str]]
    inspect: Callable[[RunContext, str], dict[str, Any] | None]  # evidence when the check fails
    # State checks re-inspect entities with open findings and resolve them when the check passes. Event checks
    # (judged on one input, e.g. a settlement file) set this False: a later input passing says nothing about the
    # earlier one, so their findings are only resolved by staff.
    auto_resolve: bool = True


@dataclass(frozen=True)
class Finding:
    """A failed check for one entity; added to the entity's case."""

    domain: str
    check_id: str
    entity: str
    evidence: dict[str, Any] = field(default_factory=dict)  # curated snapshot


@dataclass(frozen=True)
class DataQualityFinding:
    check_id: str
    entity: str
    source: str
    detail: str


@dataclass
class RunResult:
    domain: str
    check_id: str
    as_of: datetime
    bundle_hash: str
    findings: list[Finding] = field(default_factory=list)
    data_quality: list[DataQualityFinding] = field(default_factory=list)
    checked: list[str] = field(default_factory=list)  # entities whose open findings may resolve (state checks)


def snapshot(value: Any) -> Any:
    """Plain, JSON-safe copy of evidence for the case's snapshot."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: snapshot(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, Mapping):
        return {str(k): snapshot(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [snapshot(v) for v in value]
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def validate(detector: Detector, bundle: Bundle) -> None:
    if detector.check_id not in bundle.checks:
        raise DetectorRefused(f"check {detector.check_id} is not in the bundle")


def run_detector(
    detector: Detector,
    bundle: Bundle,
    source: Any,
    as_of: datetime,
    new_input: Mapping[str, Any] | None = None,
    open_entities: Iterable[str] = (),
) -> RunResult:
    """Run one detector. `open_entities` are entities with an open finding for the check (from the case store)."""
    validate(detector, bundle)
    ctx = RunContext(source, as_of, bundle.check(detector.check_id), dict(new_input or {}))
    result = RunResult(bundle.domain, detector.check_id, as_of, bundle.hash)
    entities = list(detector.candidates(ctx)) + (list(open_entities) if detector.auto_resolve else [])
    for entity in dict.fromkeys(entities):  # de-duplicated, in order
        try:
            evidence = detector.inspect(ctx, entity)
        except SourceUnavailable as exc:
            result.data_quality.append(DataQualityFinding(detector.check_id, entity, exc.source, str(exc)))
            continue
        if detector.auto_resolve:
            result.checked.append(entity)
        if evidence is not None:
            result.findings.append(Finding(bundle.domain, detector.check_id, entity, snapshot(evidence)))
    return result
