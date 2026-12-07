from __future__ import annotations

from datetime import datetime

from core.detectors import run_detector
from payments.detectors import DETECTORS
from payments.sources import FixtureSource
from tests.conftest import FIXTURE

CMAP_FILE = "settlement file with the CMAP (name not recorded)"


def run(bundle, source, as_of, files=(CMAP_FILE,)):
    return run_detector(DETECTORS["cfs-paid-means-paydb-paid"], bundle, source, as_of, {"files": list(files)})


def test_reg11868556_fails_the_check(bundle, as_of):
    result = run(bundle, FixtureSource(FIXTURE), as_of)
    assert [f.entity for f in result.findings] == ["REG11868556"]
    assert result.bundle_hash == bundle.hash
    snap = result.findings[0].evidence
    assert snap["cfs_invoice"]["amount_due"] == "0"
    assert {i["invoice_id"] for i in snap["invoices_on_number"]} == {11868556, 11919233}


def test_no_case_when_cfs_still_owes(bundle, as_of, fixture_data, write_fixture):
    fixture_data["cfs_invoices"][0]["amount_due"] = "30.00"
    assert run(bundle, FixtureSource(write_fixture(fixture_data)), as_of).findings == []


def test_no_case_inside_the_within_period(bundle):
    assert run(bundle, FixtureSource(FIXTURE), datetime(2026, 9, 4, 12)).findings == []


def test_a_repeated_fully_paid_row_does_not_restart_the_wait(bundle, fixture_data, write_fixture):
    # Hypothetical: the CMAP row (2026-09-04) delivered again two days later. The one-day wait counts from the first.
    cmap = next(r for r in fixture_data["settlement_rows"] if r["record_type"] == "CMAP")
    fixture_data["settlement_rows"].append({**cmap, "application_date": "2026-09-06"})
    result = run(bundle, FixtureSource(write_fixture(fixture_data)), datetime(2026, 9, 6, 12))
    assert [f.entity for f in result.findings] == ["REG11868556"]


def test_cfs_unavailable_is_a_data_quality_finding_not_a_case(bundle, as_of):
    source = FixtureSource(FIXTURE)
    source.unavailable.add("cfs")
    result = run(bundle, source, as_of)
    assert result.findings == []
    assert [(d.entity, d.source) for d in result.data_quality] == [("REG11868556", "cfs")]


def test_number_with_only_credit_card_invoices_is_not_a_candidate(bundle, as_of, fixture_data, write_fixture):
    fixture_data["invoices"] = [i for i in fixture_data["invoices"] if i["payment_method"] == "CC"]
    fixture_data["references"] = [r for r in fixture_data["references"] if r["invoice_id"] == 11919233]
    assert run(bundle, FixtureSource(write_fixture(fixture_data)), as_of, files=()).findings == []

