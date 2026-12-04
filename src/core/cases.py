"""Case store: one case per (domain, entity), a finding per failed check, insert-only evidence and history.

SQLite from the standard library for the POC. Evidence and history rows can't be changed or deleted, and cases
and findings can't be deleted (database triggers). Each detector run and tool call is an entry in the decision log
(`core.audit`) in the same database. Postgres with a role per component comes with TEST runs.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from core.audit import DecisionLog, default_anchors, tracer
from core.detectors import RunResult

SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
    id INTEGER PRIMARY KEY,
    domain TEXT NOT NULL,
    entity TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('open', 'resolved')),
    UNIQUE (domain, entity)
);
CREATE TABLE IF NOT EXISTS findings (
    id INTEGER PRIMARY KEY,
    case_id INTEGER NOT NULL REFERENCES cases(id),
    check_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('open', 'resolved')),
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    UNIQUE (case_id, check_id)
);
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY,
    finding_id INTEGER NOT NULL REFERENCES findings(id),
    run_id TEXT NOT NULL,
    event TEXT NOT NULL CHECK (event IN ('opened', 'seen', 'resolved', 'reopened')),
    bundle_hash TEXT NOT NULL,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS evidence (
    id INTEGER PRIMARY KEY,
    finding_id INTEGER NOT NULL REFERENCES findings(id),
    run_id TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    content TEXT NOT NULL,
    hash TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS evidence_no_update BEFORE UPDATE ON evidence BEGIN SELECT RAISE(ABORT, 'evidence is insert-only'); END;
CREATE TRIGGER IF NOT EXISTS evidence_no_delete BEFORE DELETE ON evidence BEGIN SELECT RAISE(ABORT, 'evidence is insert-only'); END;
CREATE TRIGGER IF NOT EXISTS history_no_update BEFORE UPDATE ON history BEGIN SELECT RAISE(ABORT, 'history is insert-only'); END;
CREATE TRIGGER IF NOT EXISTS history_no_delete BEFORE DELETE ON history BEGIN SELECT RAISE(ABORT, 'history is insert-only'); END;
CREATE TRIGGER IF NOT EXISTS cases_no_delete BEFORE DELETE ON cases BEGIN SELECT RAISE(ABORT, 'cases are never deleted'); END;
CREATE TRIGGER IF NOT EXISTS findings_no_delete BEFORE DELETE ON findings BEGIN SELECT RAISE(ABORT, 'findings are never deleted'); END;
"""


def _canonical(evidence: dict[str, Any]) -> str:
    return json.dumps(evidence, sort_keys=True, separators=(",", ":"))


class CaseStore:
    def __init__(self, path: Path | str, anchors: Path | str | None = None):
        self.db = sqlite3.connect(path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(SCHEMA)
        self.log = DecisionLog(self.db, anchors or default_anchors(path))

    def close(self) -> None:
        self.db.close()

    def record(self, result: RunResult, run_id: str | None = None) -> str:
        """Apply one detector run: open, update, resolve or reopen findings, and log the run, in one transaction.
        If the log entry can't be written, nothing is applied and `AuditUnavailable` is raised."""
        run_id = run_id or str(uuid.uuid4())
        with tracer.start_as_current_span("detector_run", attributes={"case.check": result.check_id}):
            events = self._apply(result, run_id)
        self.log.anchor()
        return run_id

    def _apply(self, result: RunResult, run_id: str) -> dict[str, int]:
        domain = result.domain
        at = result.as_of.isoformat()
        failed = {f.entity: f for f in result.findings}
        events = {"opened": 0, "seen": 0, "reopened": 0, "resolved": 0}
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for finding in result.findings:
                case_id = self._case_id(domain, finding.entity)
                row = self.db.execute(
                    "SELECT id, status FROM findings WHERE case_id = ? AND check_id = ?", (case_id, result.check_id)
                ).fetchone()
                if row is None:
                    fid = self.db.execute(
                        "INSERT INTO findings (case_id, check_id, status, first_seen, last_seen)"
                        " VALUES (?, ?, 'open', ?, ?)",
                        (case_id, result.check_id, at, at),
                    ).lastrowid
                    event = "opened"
                else:
                    fid = row["id"]
                    event = "reopened" if row["status"] == "resolved" else "seen"
                    self.db.execute(
                        "UPDATE findings SET status = 'open', last_seen = ? WHERE id = ?",
                        (at, fid),
                    )
                events[event] += 1
                self._history(fid, run_id, event, result.bundle_hash, at)
                self._evidence(fid, run_id, at, finding.evidence)
                self._refresh_case(case_id)
            # Entities inspected this run that didn't fail: their open findings for this check resolve.
            # Entities with a data-quality finding aren't in `checked`, so their findings stay as they are.
            for entity in result.checked:
                if entity in failed:
                    continue
                row = self.db.execute(
                    "SELECT f.id, f.case_id FROM findings f JOIN cases c ON c.id = f.case_id"
                    " WHERE c.domain = ? AND c.entity = ? AND f.check_id = ? AND f.status = 'open'",
                    (domain, entity, result.check_id),
                ).fetchone()
                if row:
                    self.db.execute("UPDATE findings SET status = 'resolved' WHERE id = ?", (row["id"],))
                    events["resolved"] += 1
                    self._history(row["id"], run_id, "resolved", result.bundle_hash, at)
                    self._refresh_case(row["case_id"])
            sources: dict[str, int] = {}
            for dq in result.data_quality:
                sources[dq.source] = sources.get(dq.source, 0) + 1
            self.log.append("detector_run", run_id, {
                "domain": domain, "check": result.check_id, "as_of": at, "bundle_hash": result.bundle_hash,
                "entities_checked": len(result.checked), "findings": len(result.findings), "cases": events,
                "unavailable_sources": sources, "outcome": "ok"})
        return events

    def open_entities(self, domain: str, check_id: str) -> list[str]:
        """Entities with an open finding for the check, for the detector to re-inspect."""
        return [r[0] for r in self.db.execute(
            "SELECT c.entity FROM findings f JOIN cases c ON c.id = f.case_id"
            " WHERE c.domain = ? AND f.check_id = ? AND f.status = 'open' ORDER BY f.id", (domain, check_id))]

    def get_case(self, domain: str, entity: str) -> dict[str, Any] | None:
        case = self.db.execute("SELECT * FROM cases WHERE domain = ? AND entity = ?", (domain, entity)).fetchone()
        if case is None:
            return None
        findings = []
        for f in self.db.execute("SELECT * FROM findings WHERE case_id = ? ORDER BY id", (case["id"],)):
            history = [dict(h) for h in self.db.execute("SELECT run_id, event, bundle_hash, at FROM history"
                                                         " WHERE finding_id = ? ORDER BY id", (f["id"],))]
            ev = self.db.execute(
                "SELECT content, hash, observed_at, run_id FROM evidence WHERE finding_id = ? ORDER BY id DESC LIMIT 1",
                (f["id"],),
            ).fetchone()
            evidence = {"content": json.loads(ev["content"]), "hash": ev["hash"], "observed_at": ev["observed_at"],
                        "run_id": ev["run_id"]} if ev else None
            findings.append({**{k: f[k] for k in ("check_id", "status", "first_seen", "last_seen")},
                             "history": history, "evidence": evidence})
        return {"id": case["id"], "domain": case["domain"], "entity": case["entity"], "status": case["status"],
                "findings": findings}

    def case_by_id(self, case_id: int) -> dict[str, Any] | None:
        row = self.db.execute("SELECT domain, entity FROM cases WHERE id = ?", (case_id,)).fetchone()
        return None if row is None else self.get_case(row["domain"], row["entity"])

    def log_tool_call(self, entry: dict[str, Any]) -> None:
        """Append one tool call to the decision log. Raises `AuditUnavailable` if it can't; callers fail closed."""
        self.log.append("tool_call", entry["run_id"], entry, case_id=entry.get("case_id"))

    def tool_calls(self, run_id: str | None = None) -> list[dict[str, Any]]:
        return self.log.entries("tool_call", run_id)

    def list_cases(self, domain: str, status: str | None = None, check_id: str | None = None) -> list[dict[str, Any]]:
        sql = ("SELECT DISTINCT c.entity FROM cases c JOIN findings f ON f.case_id = c.id WHERE c.domain = ?")
        args: list[Any] = [domain]
        if status:
            sql += " AND c.status = ?"
            args.append(status)
        if check_id:
            sql += " AND f.check_id = ?"
            args.append(check_id)
        return [self.get_case(domain, r["entity"]) for r in self.db.execute(sql + " ORDER BY c.id", args)]

    # ---- helpers ------------------------------------------------------------------------------------------------

    def _case_id(self, domain: str, entity: str) -> int:
        self.db.execute(
            "INSERT INTO cases (domain, entity, status) VALUES (?, ?, 'open') ON CONFLICT (domain, entity) DO NOTHING",
            (domain, entity),
        )
        return self.db.execute("SELECT id FROM cases WHERE domain = ? AND entity = ?", (domain, entity)).fetchone()[0]

    def _refresh_case(self, case_id: int) -> None:
        self.db.execute(
            "UPDATE cases SET status = CASE WHEN EXISTS (SELECT 1 FROM findings WHERE case_id = ? AND status = 'open')"
            " THEN 'open' ELSE 'resolved' END WHERE id = ?",
            (case_id, case_id),
        )

    def _history(self, fid: int, run_id: str, event: str, bundle_hash: str, at: str) -> None:
        self.db.execute(
            "INSERT INTO history (finding_id, run_id, event, bundle_hash, at) VALUES (?, ?, ?, ?, ?)",
            (fid, run_id, event, bundle_hash, at),
        )

    def _evidence(self, fid: int, run_id: str, observed_at: str, evidence: dict[str, Any]) -> None:
        """Store a snapshot when it differs from the finding's latest one."""
        content = _canonical(evidence)
        digest = hashlib.sha256(content.encode()).hexdigest()
        latest = self.db.execute(
            "SELECT hash FROM evidence WHERE finding_id = ? ORDER BY id DESC LIMIT 1", (fid,)
        ).fetchone()
        if latest is None or latest["hash"] != digest:
            self.db.execute(
                "INSERT INTO evidence (finding_id, run_id, observed_at, content, hash) VALUES (?, ?, ?, ?, ?)",
                (fid, run_id, observed_at, content, digest),
            )
