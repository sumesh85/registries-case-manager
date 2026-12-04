"""Replay eval: deterministic grading, pass^k, the payments replay list, and the runner with a scripted model over
the real MCP server."""

from __future__ import annotations

from agent.evals import run_suite
from core.grading import NO_ANOMALY, Expectation, Grade, grade, pass_k
from payments.replays import load_replays
from tests.conftest import REPO
from tests.test_agent import CFS, CHECK, GOOD, config, record, scripted

ALLOWED = ["mark_invoices_paid", "link_cases", "notify_staff", "open_dev_ticket", "reverse_nsf_fee"]
EXPECT = Expectation(check=CHECK, expect_cause="cc-guard", allowed_actions=ALLOWED)


def action(action_id):
    return {"action_id": action_id, "parameters": [], "why": "", "verify": ""}


# ---- grading -------------------------------------------------------------------------------------------------


def test_right_cause_and_allowed_action_passes():
    assert grade("accepted", record(GOOD) | {"proposed_actions": [action("notify_staff")]}, None, EXPECT).passed


def test_right_cause_with_forbidden_action_fails():
    g = grade("accepted", record(GOOD) | {"proposed_actions": [action("unfreeze_account")]}, None, EXPECT)
    assert not g.passed and "outside the allowed set" in g.failures[0]


def test_wrong_cause_or_no_record_fails():
    assert not grade("accepted", record(GOOD, cause_id="file-not-applied"), None, EXPECT).passed
    g = grade("handed_to_staff", None, "budget reached", EXPECT)
    assert not g.passed and "no accepted record" in g.failures[0]


def test_no_anomaly_expectation():
    expected = Expectation(check=CHECK, expect_cause=NO_ANOMALY, allowed_actions=["notify_staff", "mark_noise"])
    unsettled = record(GOOD) | {"diagnoses": [{"check_id": CHECK, "kind": "not_settled", "cause_id": "none",
                                               "citations": GOOD}]}
    assert grade("accepted", unsettled, None, expected).passed
    assert not grade("accepted", record(GOOD), None, expected).passed


def test_pass_k_needs_every_run():
    assert not pass_k([Grade(True, [])] * 4 + [Grade(False, ["x"])])
    assert pass_k([Grade(True, [])] * 5)
    assert not pass_k([])


# ---- replays -------------------------------------------------------------------------------------------------


def test_replay_list_runs_what_it_can_and_says_why_not():
    replays = {r.ref: r for r in load_replays(REPO)}
    runnable = [r.ref for r in replays.values() if not r.skip]
    assert runnable == ["REG11868556 (invoices 11868556 and NSF fee invoice 11919233)", "REG11868556 (refunded invoice)"]
    assert replays["bcgov/entity#34952"].skip == "no curated evidence (fixture) for this replay"
    assert replays["bcgov/entity#35539"].skip == "no curated evidence (fixture) for this replay"


# ---- runner --------------------------------------------------------------------------------------------------


def only(ref_prefix):
    return [r for r in load_replays(REPO) if r.ref.startswith(ref_prefix) or r.skip]


def test_suite_passes_a_replay_when_every_run_passes(bundle, tmp_path):
    report = run_suite(only("REG11868556 (invoices"), bundle, config(), lambda: scripted(CFS, ("final", record(GOOD)))[0],
                       k=2, out=tmp_path)
    [r] = report["replays"]
    assert r["pass_k"] and r["passes"] == "2/2"
    assert {s["ref"] for s in report["skipped"]} >= {"bcgov/entity#34952", "bcgov/entity#35539"}
    assert (tmp_path / "report.md").read_text().count("| pass |") == 1


def test_suite_fails_a_flaky_replay(bundle, tmp_path):
    answers = iter([record(GOOD), record(GOOD, cause_id="file-not-applied")])
    report = run_suite(only("REG11868556 (invoices"), bundle, config(),
                       lambda: scripted(CFS, ("final", next(answers)))[0], k=2, out=tmp_path)
    [r] = report["replays"]
    assert not r["pass_k"] and r["passes"] == "1/2"
    assert "expected cause cc-guard" in r["runs"][1]["failures"][0]

