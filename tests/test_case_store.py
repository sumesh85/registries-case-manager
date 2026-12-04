"""Case store: one case per entity, a finding per failed check, insert-only evidence and history."""

from __future__ import annotations

import sqlite3
from datetime import timedelta

import pytest

from core.cases import CaseStore
from core.detectors import run_detector
from payments.detectors import DETECTORS
from payments.sources import FixtureSource
from tests.conftest import FIXTURE

CMAP_FILE = "settlement file with the CMAP (name not recorded)"


@pytest.fixture
def store(tmp_path):
    s = CaseStore(tmp_path / "cases.db")
    yield s
    s.close()


def detect(store, check, bundle, source, as_of, files=(CMAP_FILE,)):
    detector = DETECTORS[check]
    result = run_detector(detector, bundle, source, as_of, {"files": list(files)},
                          open_entities=store.open_entities(bundle.domain, check))
    store.record(result)
    return result


def test_reg11868556_is_one_case_with_two_findings(store, bundle, as_of):
    for check in ("cfs-paid-means-paydb-paid", "no-nsf-on-refunded-invoice"):
        detect(store, check, bundle, FixtureSource(FIXTURE), as_of)
    cases = store.list_cases("payments")
    assert [c["entity"] for c in cases] == ["REG11868556"]
    case = cases[0]
    assert case["status"] == "open"
    assert [f["check_id"] for f in case["findings"]] == ["cfs-paid-means-paydb-paid", "no-nsf-on-refunded-invoice"]
    assert case["findings"][0]["evidence"]["content"]["cfs_invoice"]["amount_due"] == "0"
    assert case["findings"][0]["history"][0]["bundle_hash"] == bundle.hash


def test_same_failure_again_updates_the_finding(store, bundle, as_of):
    detect(store, "cfs-paid-means-paydb-paid", bundle, FixtureSource(FIXTURE), as_of)
    detect(store, "cfs-paid-means-paydb-paid", bundle, FixtureSource(FIXTURE), as_of + timedelta(days=1))
    (finding,) = store.get_case("payments", "REG11868556")["findings"]
    assert [h["event"] for h in finding["history"]] == ["opened", "seen"]
    assert finding["last_seen"] > finding["first_seen"]
    rows = store.db.execute("SELECT COUNT(*) FROM evidence").fetchone()[0]
    assert rows == 1  # unchanged evidence isn't stored twice


def test_finding_resolves_when_the_check_passes_and_reopens_when_it_fails(store, bundle, as_of, fixture_data,
                                                                          write_fixture):
    detect(store, "cfs-paid-means-paydb-paid", bundle, FixtureSource(FIXTURE), as_of)
    for inv in fixture_data["invoices"]:
        inv["status"] = "PAID"
    paid = FixtureSource(write_fixture(fixture_data))
    detect(store, "cfs-paid-means-paydb-paid", bundle, paid, as_of + timedelta(days=1), files=())
    assert store.get_case("payments", "REG11868556")["status"] == "resolved"

    detect(store, "cfs-paid-means-paydb-paid", bundle, FixtureSource(FIXTURE), as_of + timedelta(days=2))
    case = store.get_case("payments", "REG11868556")
    assert case["status"] == "open"
    assert [h["event"] for h in case["findings"][0]["history"]] == ["opened", "resolved", "reopened"]


def test_case_stays_open_while_any_finding_is_open(store, bundle, as_of, fixture_data, write_fixture):
    for check in ("cfs-paid-means-paydb-paid", "no-nsf-on-refunded-invoice"):
        detect(store, check, bundle, FixtureSource(FIXTURE), as_of)
    for inv in fixture_data["invoices"]:
        inv["status"] = "PAID"
    detect(store, "cfs-paid-means-paydb-paid", bundle, FixtureSource(write_fixture(fixture_data)),
           as_of + timedelta(days=1), files=())
    case = store.get_case("payments", "REG11868556")
    assert [(f["check_id"], f["status"]) for f in case["findings"]] == [
        ("cfs-paid-means-paydb-paid", "resolved"), ("no-nsf-on-refunded-invoice", "open")]
    assert case["status"] == "open"


def test_unreadable_source_leaves_the_finding_unchanged(store, bundle, as_of):
    detect(store, "cfs-paid-means-paydb-paid", bundle, FixtureSource(FIXTURE), as_of)
    source = FixtureSource(FIXTURE)
    source.unavailable.add("cfs")
    result = detect(store, "cfs-paid-means-paydb-paid", bundle, source, as_of + timedelta(days=1))
    assert [d.entity for d in result.data_quality] == ["REG11868556"]
    (finding,) = store.get_case("payments", "REG11868556")["findings"]
    assert finding["status"] == "open" and [h["event"] for h in finding["history"]] == ["opened"]


@pytest.mark.parametrize("sql", [
    "UPDATE evidence SET content = '{}'",
    "DELETE FROM evidence",
    "UPDATE history SET event = 'seen'",
    "DELETE FROM history",
    "DELETE FROM findings",
    "DELETE FROM cases",
])
def test_evidence_history_and_cases_cannot_be_changed_or_deleted(store, bundle, as_of, sql):
    detect(store, "cfs-paid-means-paydb-paid", bundle, FixtureSource(FIXTURE), as_of)
    with pytest.raises(sqlite3.IntegrityError):
        with store.db:
            store.db.execute(sql)


def test_event_check_finding_is_not_resolved_by_a_later_file(store, bundle, as_of, fixture_data, write_fixture):
    # Hypothetical PAD payment after the recorded return: a flip-flop, which is an event check.
    later = "later file"
    fixture_data["files"].append({"key": later, "processed": True, "processed_on": None})
    fixture_data["settlement_rows"].append(
        {"file": later, "record_type": "PADP", "source_txn": None, "target_type": "INV",
         "target_number": "REG11868556", "target_status": "Fully PAID", "application_amount": None,
         "application_date": "2026-09-10", "application_id": None})
    detect(store, "no-flip-flop", bundle, FixtureSource(write_fixture(fixture_data)), as_of, files=(later,))
    detect(store, "no-flip-flop", bundle, FixtureSource(FIXTURE), as_of + timedelta(days=1), files=(later,))
    assert store.get_case("payments", "REG11868556")["findings"][0]["status"] == "open"
