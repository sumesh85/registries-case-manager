"""Decision log: append-only, hash-chained entries for every detector run, tool call and model call.

Each entry holds the previous entry's hash, and the chain's head is appended to an anchor file at the end of each
run. `verify` recomputes the chain and checks it against every anchor, so an edited entry is caught even when every
later hash is recomputed. Entries hold IDs, hashes, counts and outcomes only: never tool arguments, results,
prompts or replies.

SQLite for the POC: insert-only through triggers, and the anchor file sits next to the database. Postgres with an
insert-only role, and an anchor store no database role can write, come with TEST runs.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from opentelemetry import trace

GENESIS = "0" * 64

SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_log (
    seq INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    run_id TEXT NOT NULL,
    case_id INTEGER,
    trace_id TEXT,
    body TEXT NOT NULL,
    prev_hash TEXT NOT NULL UNIQUE,
    hash TEXT NOT NULL UNIQUE
);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_log BEGIN SELECT RAISE(ABORT, 'the decision log is insert-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_log BEGIN SELECT RAISE(ABORT, 'the decision log is insert-only'); END;
"""

FIELDS = ("seq", "at", "kind", "run_id", "case_id", "trace_id", "body", "prev_hash")

tracer = trace.get_tracer("case-manager")


class AuditUnavailable(Exception):
    """The log couldn't be written. The action it would record must not complete."""


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str, separators=(",", ":"))


def digest(value: Any) -> str:
    """sha256 of a value's canonical JSON; strings are hashed as they are."""
    text = value if isinstance(value, str) else canonical(value)
    return hashlib.sha256(text.encode()).hexdigest()


def entry_hash(entry: dict[str, Any]) -> str:
    return digest({k: entry[k] for k in FIELDS})


def current_trace_id() -> str | None:
    context = trace.get_current_span().get_span_context()
    return format(context.trace_id, "032x") if context.is_valid else None


def default_anchors(db_path: Path | str) -> Path:
    return Path(f"{db_path}.anchors.jsonl")


class DecisionLog:
    """The log in a case store's database. `conn` may be shared with the case store, so a detector run's entry is
    written in the same transaction as its case changes."""

    def __init__(self, conn: sqlite3.Connection, anchors: Path | str):
        self.db = conn
        self.anchors = Path(anchors)
        self.db.executescript(SCHEMA)

    @classmethod
    def open(cls, db_path: Path | str, anchors: Path | str | None = None) -> DecisionLog:
        return cls(sqlite3.connect(db_path, timeout=30), anchors or default_anchors(db_path))

    def append(self, kind: str, run_id: str, body: dict[str, Any], case_id: int | None = None) -> str:
        """Add one entry and return its hash. Inside a caller's transaction the entry commits or rolls back with
        it; otherwise it takes the write lock itself, so writers in other processes can't fork the chain."""
        own = not self.db.in_transaction
        try:
            if own:
                self.db.execute("BEGIN IMMEDIATE")
            head = self.db.execute("SELECT seq, hash FROM audit_log ORDER BY seq DESC LIMIT 1").fetchone()
            entry = {"seq": head[0] + 1 if head else 1, "at": datetime.now(UTC).isoformat(), "kind": kind,
                     "run_id": run_id, "case_id": case_id, "trace_id": current_trace_id(), "body": canonical(body),
                     "prev_hash": head[1] if head else GENESIS}
            entry["hash"] = entry_hash(entry)
            self.db.execute(f"INSERT INTO audit_log ({', '.join(FIELDS)}, hash) VALUES "
                            f"({', '.join(':' + k for k in FIELDS)}, :hash)", entry)
            if own:
                self.db.commit()
        except Exception as exc:
            if own and self.db.in_transaction:
                self.db.rollback()
            raise AuditUnavailable(f"decision log not written: {type(exc).__name__}") from exc
        return entry["hash"]

    def anchor(self) -> None:
        """Append the chain's head to the anchor file. Called at the end of each run."""
        head = self.db.execute("SELECT seq, hash FROM audit_log ORDER BY seq DESC LIMIT 1").fetchone()
        if head is None:
            return
        try:
            with self.anchors.open("a", encoding="utf-8") as f:
                f.write(canonical({"seq": head[0], "hash": head[1], "at": datetime.now(UTC).isoformat()}) + "\n")
        except OSError as exc:
            raise AuditUnavailable(f"anchor not written: {type(exc).__name__}") from exc

    def entries(self, kind: str | None = None, run_id: str | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT seq, kind, run_id, case_id, trace_id, body FROM audit_log WHERE 1 = 1", []
        if kind:
            sql, args = sql + " AND kind = ?", [*args, kind]
        if run_id:
            sql, args = sql + " AND run_id = ?", [*args, run_id]
        return [{"seq": r[0], "kind": r[1], "run_id": r[2], "case_id": r[3], "trace_id": r[4], **json.loads(r[5])}
                for r in self.db.execute(sql + " ORDER BY seq", args)]


@dataclass
class Verification:
    entries: int = 0
    anchors: int = 0
    unanchored: int = 0  # entries after the last anchor, e.g. from a run that stopped before it could anchor
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


def verify(db_path: Path | str, anchors: Path | str | None = None) -> Verification:
    """Recompute the chain and check it against every anchor. Problems name positions and reasons, never content."""
    anchors = Path(anchors or default_anchors(db_path))
    result = Verification()
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = conn.execute(f"SELECT {', '.join(FIELDS)}, hash FROM audit_log ORDER BY seq").fetchall()
    except sqlite3.DatabaseError as exc:
        result.problems.append(f"the decision log can't be read: {type(exc).__name__}")
        return result
    finally:
        conn.close()
    chain: dict[int, str] = {}
    prev, expected_seq = GENESIS, 1
    for row in rows:
        entry = dict(zip((*FIELDS, "hash"), row))
        seq = entry["seq"]
        if seq != expected_seq:
            result.problems.append(f"entry {seq}: expected entry {expected_seq} here (entries removed or reordered)")
        if entry["prev_hash"] != prev:
            result.problems.append(f"entry {seq}: doesn't link to the entry before it")
        if entry_hash(entry) != entry["hash"]:
            result.problems.append(f"entry {seq}: its hash doesn't match its content (entry altered)")
        chain[seq] = entry["hash"]
        prev, expected_seq = entry["hash"], seq + 1
    result.entries = len(rows)

    marks = []
    if anchors.exists():
        for n, line in enumerate(anchors.read_text(encoding="utf-8").splitlines(), 1):
            try:
                marks.append((n, json.loads(line)))
            except json.JSONDecodeError:
                result.problems.append(f"anchor line {n}: not readable")
    elif rows:
        result.problems.append("no anchor file: the chain can't be checked against anything outside the database")
    for n, mark in marks:
        seq, want = mark.get("seq"), mark.get("hash")
        if seq not in chain:
            result.problems.append(f"anchor line {n}: entry {seq} is missing (log truncated)")
        elif chain[seq] != want:
            result.problems.append(f"anchor line {n}: entry {seq} doesn't match the anchored head (chain rewritten)")
    result.anchors = len(marks)
    last = max((m.get("seq") or 0 for _, m in marks), default=0)
    result.unanchored = sum(1 for s in chain if s > last)
    return result
