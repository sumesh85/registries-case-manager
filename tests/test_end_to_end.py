"""End to end on a fixture (foundation 4.3 and 8.1): `cli detect run` opens one case per entity with a finding per
failed check, the agent investigates the case through the real MCP server, and `cli audit verify` finds the
decision log intact. The model is scripted; no call leaves the machine."""

from __future__ import annotations

from agent.runtime import ACCEPTED
from cli import main as cli
from core.cases import CaseStore
from tests.conftest import FIXTURE
from tests.test_agent import cite, run, scripted

CFS_PAID, REFUNDED = "cfs-paid-means-paydb-paid", "no-nsf-on-refunded-invoice"
PAID = [cite("r1", "findings.evidence.cfs_invoice.amount_due", "0")]
RETURNED = [cite("r1", "findings.evidence.settlement_rows.application_date", "2026-08-31")]


def detect(db, *extra):
    return cli(["detect", "run", "--fixture", str(FIXTURE), "--case-store", str(db), *extra])


def hypothesis(check, cause_id, verdict="unknown", evidence=()):
    return {"check_id": check, "cause_id": cause_id, "cause": cause_id, "verdict": verdict,
            "evidence_for": list(evidence), "evidence_against": []}


RECORD = {
    "observations": [{"text": "CFS shows nothing owing", "citations": PAID},
                     {"text": "The return was applied on 2026-08-31", "citations": RETURNED}],
    "expected_behaviour": [CFS_PAID, REFUNDED],
    "hypotheses": [hypothesis(CFS_PAID, "cc-guard", "holds", PAID),
                   hypothesis(REFUNDED, "before-refund-check", "holds", RETURNED)],
    "rejected_alternatives": [],
    "diagnoses": [{"check_id": CFS_PAID, "kind": "known", "cause_id": "cc-guard", "citations": PAID},
                  {"check_id": REFUNDED, "kind": "known", "cause_id": "before-refund-check", "citations": RETURNED}],
    "proposed_actions": [], "uncertainty": "none"}


def test_detect_run_opens_one_case_with_a_finding_per_failed_check(tmp_path, capsys):
    db = tmp_path / "cases.db"
    assert detect(db) == 0
    store = CaseStore(db)
    [case] = store.list_cases("payments", status="open")
    store.close()
    assert case["entity"] == "REG11868556"
    assert sorted(f["check_id"] for f in case["findings"] if f["status"] == "open") == [CFS_PAID, REFUNDED]
    assert "case 1 REG11868556: " in capsys.readouterr().out
    assert detect(db) == 0  # a second run sees the same findings and opens nothing new
    store = CaseStore(db)
    assert len(store.list_cases("payments")) == 1
    store.close()


def test_detect_run_for_one_check(tmp_path):
    db = tmp_path / "new folder" / "cases.db"  # the case store's folder is created
    assert detect(db, "--check", CFS_PAID) == 0
    store = CaseStore(db)
    [case] = store.list_cases("payments")
    store.close()
    assert [f["check_id"] for f in case["findings"]] == [CFS_PAID]


def test_detect_run_refuses_prod_test_and_unknown_checks(tmp_path):
    db = tmp_path / "cases.db"
    assert detect(db, "--env", "prod") == 2
    assert detect(db, "--env", "test") == 2
    assert detect(db, "--check", "no-such-check") == 2
    assert not db.exists()


def test_fixture_to_verified_log(tmp_path, bundle):
    db = tmp_path / "cases.db"
    assert detect(db) == 0
    out = run(db, bundle, scripted(("final", RECORD))[0])
    assert out.status == ACCEPTED, (out.reason, out.rejections)
    assert [d["cause_id"] for d in out.record["diagnoses"]] == ["cc-guard", "before-refund-check"]
    assert cli(["audit", "verify", "--case-store", str(db)]) == 0
