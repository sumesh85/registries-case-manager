"""The reasoning record: its JSON schema, built per case from the bundle, and the checks it must pass before it is
stored (schema, citations against this run's tool results, proposals from the catalogue).

The investigation path isn't written by the model: the runtime attaches the calls it actually made.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any

import jsonschema

from core.knowledge import Bundle

KNOWN, NEW, NOT_SETTLED = "known", "new", "not_settled"
NO_CAUSE = "none"  # cause_id for a new cause or an unsettled diagnosis
HOLDS, DOES_NOT_HOLD, UNKNOWN = "holds", "does_not_hold", "unknown"
VERDICTS = [HOLDS, DOES_NOT_HOLD, UNKNOWN]

# Identifier-like values the checks compare exactly. Markdown emphasis around them (`r3**`, `**CMAP**`) is a
# formatting artefact of some models' tool calls, so it's stripped before checking; prose is left alone.
_EXACT_KEYS = {"result_id", "field", "value", "name", "cause_id", "action_id", "check_id", "kind"}


def _citation() -> dict[str, Any]:
    return {
        "type": "object", "additionalProperties": False, "required": ["result_id", "field", "value"],
        "properties": {"result_id": {"type": "string"}, "field": {"type": "string"},
                       "value": {"type": ["string", "number", "boolean", "array", "null"],
                                 "description": "exactly as the result shows it; null for a field that is null"}},
    }


def record_schema(bundle: Bundle, check_ids: list[str]) -> dict[str, Any]:
    cause_ids = sorted({c["id"] for cid in check_ids for c in bundle.check(cid).get("causes", []) if "id" in c})
    action_ids = [a["id"] for a in bundle.actions]
    cites = {"type": "array", "items": _citation()}
    text = {"type": "string"}
    return {
        "type": "object", "additionalProperties": False,
        "required": ["observations", "expected_behaviour", "hypotheses", "rejected_alternatives", "diagnoses",
                     "proposed_actions", "uncertainty"],
        "properties": {
            "observations": {"type": "array", "items": {
                "type": "object", "additionalProperties": False, "required": ["text", "citations"],
                "properties": {"text": text, "citations": cites}}},
            "expected_behaviour": {"type": "array", "items": {"type": "string", "enum": check_ids}},
            "hypotheses": {"type": "array", "items": {
                "type": "object", "additionalProperties": False,
                "required": ["check_id", "cause_id", "cause", "verdict", "evidence_for", "evidence_against"],
                "properties": {"check_id": {"type": "string", "enum": check_ids},
                               "cause_id": {"type": "string", "enum": [*cause_ids, NO_CAUSE],
                                            "description": f"the known cause's ID, or {NO_CAUSE} for a new one"},
                               "cause": text,
                               "verdict": {"type": "string", "enum": VERDICTS,
                                           "description": "whether the cause's confirm condition holds"},
                               "evidence_for": cites, "evidence_against": cites}}},
            "rejected_alternatives": {"type": "array", "items": {
                "type": "object", "additionalProperties": False, "required": ["cause", "why"],
                "properties": {"cause": text, "why": text}}},
            "diagnoses": {"type": "array", "minItems": 1, "items": {
                "type": "object", "additionalProperties": False,
                "required": ["check_id", "kind", "cause_id", "citations"],
                "properties": {
                    "check_id": {"type": "string", "enum": check_ids},
                    "kind": {"type": "string", "enum": [KNOWN, NEW, NOT_SETTLED]},
                    "cause_id": {"type": "string", "enum": [*cause_ids, NO_CAUSE],
                                 "description": f"the check's cause when kind is known, else {NO_CAUSE}"},
                    "new_cause": {"type": ["object", "null"], "additionalProperties": False,
                                  "required": ["cause", "confirm"],
                                  "properties": {"cause": text, "confirm": text}, "description": "for new"},
                    "citations": cites}}},
            "proposed_actions": {"type": "array", "items": {
                "type": "object", "additionalProperties": False, "required": ["action_id", "parameters", "why", "verify"],
                "properties": {
                    "action_id": {"type": "string", "enum": action_ids},
                    "parameters": {"type": "array", "items": {
                        "type": "object", "additionalProperties": False, "required": ["name", "value", "citation"],
                        "properties": {"name": text, "value": text, "citation": _citation()}}},
                    "why": text, "verify": text}}},
            "uncertainty": text,
            # Accepted and ignored: `investigate-case` lists it, but the runtime records the real path.
            "investigation_path": {"type": "array"},
        },
    }


def strip_markdown(record: Any) -> tuple[Any, bool]:
    """A copy of the record with `*` trimmed from identifier-like values, and whether anything changed."""
    changed = False

    def walk(node: Any, key: str | None = None) -> Any:
        nonlocal changed
        if isinstance(node, dict):
            return {k: walk(v, k) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v, key) for v in node]
        if isinstance(node, str) and key in _EXACT_KEYS:
            clean = node.strip().strip("*").strip()
            changed |= clean != node
            return clean
        return node
    return walk(record), changed


def check_record(record: Any, schema: dict[str, Any], results: dict[str, Any], bundle: Bundle) -> list[str]:
    """Every problem with the record; empty when it can be accepted. `results` maps result IDs to payloads."""
    errors = [f"schema: {'/'.join(map(str, e.path)) or 'record'}: {e.message[:200]}"
              for e in jsonschema.Draft202012Validator(schema).iter_errors(record)]
    try:
        case_checks = schema["properties"]["expected_behaviour"]["items"]["enum"]  # the case's checks, per record_schema
        errors += _content_errors(record, results, bundle, case_checks)
    except (KeyError, TypeError, AttributeError, IndexError):
        pass  # too malformed to check further; the schema errors say why
    return errors


def _content_errors(record: dict[str, Any], results: dict[str, Any], bundle: Bundle, case_checks: list[str]) -> list[str]:
    """Problems beyond the schema, checked even when the schema fails so one repair can fix everything.
    `case_checks` are the checks with an open finding in the case: each needs a diagnosis."""
    diagnosed = {d["check_id"] for d in record["diagnoses"]}
    errors = [f"diagnoses: no diagnosis for {c}; add one, with kind {NOT_SETTLED} if the evidence can't settle it"
              for c in case_checks if c not in diagnosed]
    for d in record["diagnoses"]:
        causes = {c.get("id") for c in bundle.check(d["check_id"])["causes"]}
        if d["kind"] == KNOWN and d["cause_id"] not in causes:
            errors.append(f"diagnosis for {d['check_id']}: kind known needs one of its causes as cause_id: "
                          f"{sorted(c for c in causes if c)}")
        if d["kind"] != KNOWN and d["cause_id"] != NO_CAUSE:
            errors.append(f"diagnosis for {d['check_id']}: cause_id is {NO_CAUSE} unless kind is known")
        if d["kind"] == NEW and not d.get("new_cause"):
            errors.append(f"diagnosis for {d['check_id']}: a new cause needs new_cause with cause and confirm")
    errors += _verdict_errors(record, bundle)
    for where, citation in _citations(record):
        if problem := check_citation(citation, results):
            errors.append(f"{where}: {problem}")
    for i, action in enumerate(record["proposed_actions"]):
        for p in action["parameters"]:
            if _quoted(p["value"]) != _quoted(p["citation"]["value"]):
                errors.append(f"proposed_actions[{i}] {p['name']}: the value differs from its citation")
    return errors


def _verdict_errors(record: dict[str, Any], bundle: Bundle) -> list[str]:
    """Each diagnosed check has a verdict, with evidence, on every known cause that has an ID."""
    errors = []
    verdicts = {(h["check_id"], h.get("cause_id")): h for h in record["hypotheses"]}
    for check_id in dict.fromkeys(d["check_id"] for d in record["diagnoses"]):
        for cause_id in (c["id"] for c in bundle.check(check_id).get("causes", []) if "id" in c):
            h = verdicts.get((check_id, cause_id))
            if h is None:
                errors.append(f"hypotheses: no verdict on known cause {cause_id} of {check_id}; set cause_id "
                              f"{cause_id} on the hypothesis for that cause, or add one after testing its confirm "
                              f"condition")
            elif h["verdict"] == HOLDS and not h["evidence_for"]:
                errors.append(f"hypotheses: {cause_id} holds, so cite the evidence for it")
            elif h["verdict"] == DOES_NOT_HOLD and not h["evidence_against"]:
                errors.append(f"hypotheses: {cause_id} does_not_hold, so cite the evidence against it")
    for d in record["diagnoses"]:
        h = verdicts.get((d["check_id"], d["cause_id"]))
        if d["kind"] == KNOWN and h is not None and h["verdict"] != HOLDS:
            errors.append(f"diagnosis for {d['check_id']}: {d['cause_id']} is diagnosed, so its verdict is holds")
    return errors


def _citations(record: dict[str, Any]):
    for i, o in enumerate(record["observations"]):
        for c in o["citations"]:
            yield f"observations[{i}]", c
    for i, h in enumerate(record["hypotheses"]):
        for c in h["evidence_for"] + h["evidence_against"]:
            yield f"hypotheses[{i}]", c
    for i, d in enumerate(record["diagnoses"]):
        for c in d["citations"]:
            yield f"diagnoses[{i}]", c
    for i, a in enumerate(record["proposed_actions"]):
        for p in a["parameters"]:
            yield f"proposed_actions[{i}].{p['name']}", p["citation"]


def check_citation(citation: dict[str, Any], results: dict[str, Any]) -> str | None:
    """None when the cited result exists and holds the field with exactly the quoted value."""
    rid = citation["result_id"]
    if rid not in results:
        return f"cites {rid}, which no tool returned in this run"
    field, quoted = citation["field"], citation["value"]
    found = list(_values_at(results[rid], _path(field)))
    if found and any(_same(v, quoted) for v in found):
        return None
    problem = f"{rid} has no field {field}" if not found else f"{rid} {field} doesn't hold the quoted value"
    return f"{problem}; {_hint(results[rid], field, quoted)}"


def _hint(result: Any, field: str, quoted: str) -> str:
    """Where the quoted value actually is in the result, or which single fields could be cited instead."""
    holding = sorted({p for p, v in _leaves(result) if _same(v, quoted)})
    if holding:
        return f"that value is at {' or '.join(holding[:3])}; cite that field"
    under = sorted({p for p, _ in _leaves(result) if p == field or p.startswith(field + ".")})
    if under and under != [field]:
        return f"cite one field with its exact value, such as {' or '.join(under[:3])}"
    return "cite one field with its exact value, not a whole list or object"


def _leaves(node: Any, prefix: str = ""):
    """(dotted path, value) for every scalar in a result; list positions are left out (citations may add them)."""
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _leaves(v, f"{prefix}.{k}" if prefix else k)
    elif isinstance(node, list):
        for v in node:
            yield from _leaves(v, prefix)
    elif prefix:
        yield prefix, node


def _path(field: str) -> list[str | int]:
    """`invoices.0.status` and `invoices[0].status` name one element; `invoices.status` names every element."""
    return [int(t) if t.isdigit() else t for t in re.findall(r"[^.\[\]]+", field)] or [field]


def _values_at(node: Any, path: list[str | int]):
    """Values at a dotted field path anywhere in the result (the path may start at any depth)."""
    if isinstance(node, dict):
        if path[0] in node:
            yield from _follow(node[path[0]], path[1:])
        for v in node.values():
            yield from _values_at(v, path)
    elif isinstance(node, list):
        for v in node:
            yield from _values_at(v, path)


def _follow(node: Any, rest: list[str | int]):
    if not rest:
        yield node
    elif isinstance(rest[0], int):
        if isinstance(node, list) and rest[0] < len(node):
            yield from _follow(node[rest[0]], rest[1:])
        elif isinstance(node, dict) and str(rest[0]) in node:
            yield from _follow(node[str(rest[0])], rest[1:])
    elif isinstance(node, dict) and rest[0] in node:
        yield from _follow(node[rest[0]], rest[1:])
    elif isinstance(node, list):
        for v in node:
            yield from _follow(v, rest)


def _quoted(value: Any) -> str:
    """A cited value as text: a string as it is, a number, boolean or list as JSON (`11919233`, `true`, `[1]`)."""
    return value if isinstance(value, str) else json.dumps(value)


def _same(actual: Any, quoted: Any) -> bool:
    if quoted is None:  # a quoted null matches only a field that is null
        return actual is None
    quoted = _quoted(quoted)
    if isinstance(actual, (dict, list)):
        # A whole list or object may be quoted as JSON; it counts only if every value matches.
        try:
            return json.loads(quoted) == actual
        except (ValueError, TypeError):
            return False
    if isinstance(actual, bool):
        return quoted.lower() == str(actual).lower()
    if str(actual) == quoted or (actual is None and quoted.lower() in ("null", "none")):
        return True
    try:
        return Decimal(str(actual)) == Decimal(quoted)
    except (InvalidOperation, ValueError):
        return False
