"""Decision log: hash chain, anchors, verify, fail closed, spans without content."""

from __future__ import annotations

import json
import sqlite3

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from cli import main as cli_main
from core.audit import AuditUnavailable, DecisionLog, default_anchors, entry_hash, verify
from core.cases import CaseStore
from core.detectors import run_detector
from core.tool_guard import CaseGuard
from payments.detectors import DETECTORS
from payments.sources import FixtureSource
from tests.conftest import FIXTURE

CMAP_FILE = "settlement file with the CMAP (name not recorded)"
SPANS = InMemorySpanExporter()


@pytest.fixture(scope="module", autouse=True)
def tracing():
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(SPANS))
    trace.set_tracer_provider(provider)  # once per process; other tests pass their own provider explicitly
    yield


def detect(store, bundle, as_of, check="cfs-paid-means-paydb-paid"):
    return store.record(run_detector(DETECTORS[check], bundle, FixtureSource(FIXTURE), as_of, {"files": [CMAP_FILE]}))


@pytest.fixture
def path(tmp_path, bundle, as_of):
    """A case store with two anchored detector runs and two tool calls."""
    db = tmp_path / "cases.db"
    store = CaseStore(db)
    detect(store, bundle, as_of)
    guard = CaseGuard(store, "payments", caller="test", run_id="run-1")
    guard.call("get_case", 1, "see the findings", {"case_id": 1, "secret": "hunter2"}, lambda case: case)
    guard.call("get_case", 1, "again", {"case_id": 1}, lambda case: case)
    detect(store, bundle, as_of, "no-nsf-on-refunded-invoice")
    store.close()
    return db


def tamper(db, sql, *args):
    """What an administrator could do: drop the insert-only triggers, then change rows."""
    conn = sqlite3.connect(db)
    conn.executescript("DROP TRIGGER audit_no_update; DROP TRIGGER audit_no_delete;")
    conn.execute(sql, args)
    conn.commit()
    conn.close()


def rows(db):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    out = [dict(r) for r in conn.execute("SELECT * FROM audit_log ORDER BY seq")]
    conn.close()
    return out


def test_runs_and_tool_calls_form_one_chain(path):
    entries = rows(path)
    assert [e["kind"] for e in entries] == ["detector_run", "tool_call", "tool_call", "detector_run"]
    assert all(b["prev_hash"] == a["hash"] for a, b in zip(entries, entries[1:]))
    result = verify(path)
    assert result.ok and (result.entries, result.anchors, result.unanchored) == (4, 2, 0)
    run = json.loads(entries[0]["body"])
    assert run["check"] == "cfs-paid-means-paydb-paid" and run["cases"]["opened"] == 1 and run["bundle_hash"]
    assert "hunter2" not in path.read_bytes().decode("latin-1")  # arguments are hashed, never stored


def test_entries_cant_be_updated_or_deleted(path):
    conn = sqlite3.connect(path)
    for sql in ("UPDATE audit_log SET body = '{}'", "DELETE FROM audit_log"):
        with pytest.raises(sqlite3.DatabaseError, match="insert-only"):
            conn.execute(sql)
    conn.close()


def test_altered_entry_is_found(path):
    tamper(path, "UPDATE audit_log SET body = ? WHERE seq = 2", json.dumps({"outcome": "refused"}))
    assert any("entry 2: its hash doesn't match" in p for p in verify(path).problems)


def test_altered_entry_with_recomputed_chain_fails_against_the_anchor(path):
    tamper(path, "UPDATE audit_log SET body = ? WHERE seq = 2", json.dumps({"outcome": "refused"}))
    conn = sqlite3.connect(path)
    prev = None
    for e in rows(path):  # recompute every hash from the edit on, as a careful administrator would
        if prev is not None:
            e["prev_hash"] = prev
        e["hash"] = entry_hash(e)
        conn.execute("UPDATE audit_log SET prev_hash = ?, hash = ? WHERE seq = ?", (e["prev_hash"], e["hash"], e["seq"]))
        prev = e["hash"]
    conn.commit()
    conn.close()
    problems = verify(path).problems
    assert not any("doesn't match its content" in p or "doesn't link" in p for p in problems)  # the chain itself is consistent
    assert any("doesn't match the anchored head (chain rewritten)" in p for p in problems)


def test_removed_tail_is_found(path):
    tamper(path, "DELETE FROM audit_log WHERE seq = 4")
    assert any("entry 4 is missing (log truncated)" in p for p in verify(path).problems)


def test_removed_middle_entry_is_found(path):
    tamper(path, "DELETE FROM audit_log WHERE seq = 2")
    problems = verify(path).problems
    assert any("entry 3: expected entry 2" in p for p in problems)
    assert any("entry 3: doesn't link" in p for p in problems)


def test_entries_after_the_last_anchor_are_counted_not_failed(path):
    log = DecisionLog.open(path)
    log.append("tool_call", "run-2", {"outcome": "ok"})
    log.db.close()
    result = verify(path)
    assert result.ok and result.unanchored == 1


def test_missing_anchor_file_is_a_problem(path):
    default_anchors(path).unlink()
    assert any("no anchor file" in p for p in verify(path).problems)


def test_detector_run_applies_nothing_when_the_log_cant_be_written(tmp_path, bundle, as_of, monkeypatch):
    store = CaseStore(tmp_path / "cases.db")

    def fail_append(self, *args, **kwargs):
        raise AuditUnavailable("decision log not written: OperationalError")
    monkeypatch.setattr(DecisionLog, "append", fail_append)
    with pytest.raises(AuditUnavailable):
        detect(store, bundle, as_of)
    monkeypatch.undo()
    assert store.list_cases("payments") == []
    assert rows(tmp_path / "cases.db") == []
    store.close()


def test_two_writers_never_fork_the_chain(path):
    a, b = DecisionLog.open(path), DecisionLog.open(path)
    for i in range(5):
        (a if i % 2 else b).append("tool_call", "run-x", {"n": i})
    a.anchor()
    a.db.close()
    b.db.close()
    assert verify(path).ok


def test_tool_call_span_has_no_content_and_its_trace_id_is_on_the_entry(tmp_path, bundle, as_of):
    store = CaseStore(tmp_path / "cases.db")
    detect(store, bundle, as_of)
    SPANS.clear()
    CaseGuard(store, "payments", caller="test", run_id="run-1").call(
        "get_case", 1, "see the findings", {"case_id": 1}, lambda case: case)
    [span] = [s for s in SPANS.get_finished_spans() if s.name == "tool_call"]
    assert dict(span.attributes) == {"tool.name": "get_case", "tool.outcome": "ok"}
    [entry] = store.tool_calls()
    assert entry["trace_id"] == format(span.context.trace_id, "032x")
    store.close()


def test_verify_command(path, capsys):
    assert cli_main(["audit", "verify", "--case-store", str(path)]) == 0
    assert "intact: 4 entries, 2 anchors" in capsys.readouterr().out
    tamper(path, "DELETE FROM audit_log WHERE seq = 4")
    assert cli_main(["audit", "verify", "--case-store", str(path)]) == 1
    out = capsys.readouterr().out
    assert "NOT intact" in out and "entry 4 is missing" in out
