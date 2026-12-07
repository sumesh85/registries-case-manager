"""Investigator agent: context from the bundle, the record checks, and the runtime loop with a scripted model
against the real payments MCP server over stdio."""

from __future__ import annotations

import asyncio
import json
import sys

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from agent.config import AgentConfig, Budgets, ConfigRefused, ModelConfig, check_static
from agent.runtime import ACCEPTED, FAILED, HANDED_TO_STAFF, REFUSED, run_case, server_client
from core import agent_context, reasoning
from core.audit import AuditUnavailable, DecisionLog, digest, verify
from core.cases import CaseStore
from core.detectors import run_detector
from payments.detectors import DETECTORS
from payments.sources import FixtureSource
from tests.conftest import FIXTURE, REPO

CMAP_FILE = "settlement file with the CMAP (name not recorded)"
NUMBER = "REG11868556"
CHECK = "cfs-paid-means-paydb-paid"
MODEL = "google/gemma-4-26b-a4b-it-maas"


def config(**budgets) -> AgentConfig:
    return AgentConfig(model=ModelConfig(name=MODEL, location="global", project="test-project"),
                       budgets=Budgets(**budgets), cloud_allowlist=(("aiplatform.googleapis.com", "global"),))


@pytest.fixture
def db(tmp_path, bundle, as_of):
    path = tmp_path / "cases.db"
    store = CaseStore(path)
    store.record(run_detector(DETECTORS[CHECK], bundle, FixtureSource(FIXTURE), as_of, {"files": [CMAP_FILE]}))
    store.close()
    return path


def client(db, run_id="run-test"):
    return server_client([sys.executable, "-m", "payments.mcp_server", "--case-store", str(db), "--fixture",
                          str(FIXTURE), "--caller", "test-agent", "--run-id", run_id], cwd=str(REPO))


def cite(rid, field, value):
    return {"result_id": rid, "field": field, "value": value}


def record(citations, cause_id="cc-guard"):
    return {"observations": [{"text": "CFS shows nothing owing", "citations": citations}],
            "expected_behaviour": [CHECK],
            "hypotheses": [{"check_id": CHECK, "cause_id": cause_id, "cause": "credit card guard", "verdict": "holds",
                            "evidence_for": citations, "evidence_against": []}],
            "rejected_alternatives": [{"cause": "file not applied", "why": "the file was processed"}],
            "diagnoses": [{"check_id": CHECK, "kind": "known", "cause_id": cause_id, "citations": citations}],
            "proposed_actions": [], "uncertainty": "none"}


def scripted(*steps):
    """A model that plays the given steps in order: ('tool', name, args) | ('text', prose) | ('final', record)."""
    seen = []

    def model(messages, info: AgentInfo):
        seen.append(info)
        kind, *rest = steps[min(len(seen), len(steps)) - 1]
        if kind == "tool":
            return ModelResponse(parts=[ToolCallPart(rest[0], rest[1])])
        if kind == "text":
            return ModelResponse(parts=[TextPart(rest[0])])
        return ModelResponse(parts=[TextPart(json.dumps(rest[0]))])  # the record, as JSON text
    return FunctionModel(model), seen


def run(db, bundle, model, cfg=None, log=None, case_id=1, **kw):
    log = log or DecisionLog.open(db)
    try:
        kw.setdefault("run_id", "run-test")
        return asyncio.run(run_case(case_id, bundle, cfg or config(), client(db, kw["run_id"]), model, log, **kw))
    finally:
        log.db.close()


CFS = ("tool", "get_cfs_records", {"case_id": 1, "cfs_invoice_number": NUMBER, "purpose": "amount due in CFS"})
GOOD = [cite("r2", "amount_due", "0")]


# ---- context -------------------------------------------------------------------------------------------------


def test_context_has_the_checks_topic_and_an_unmarked_index(bundle):
    text = agent_context.instructions(bundle, [CHECK])
    parts = [bundle.core_skills["investigate-case"].body, bundle.primer.body,
             bundle.topics["payments-settlement-reconciliation"].skill.body, "# Other topics in this domain",
             "# Action catalogue"]
    order = [text.index(p.strip()[:60]) for p in parts]
    assert order == sorted(order)
    other = [t for t in bundle.topics if t != "payments-settlement-reconciliation"]
    assert not any(bundle.topics[t].skill.body.strip()[:80] in text for t in other)  # no other topic preloaded
    index = text[text.index("# Other topics in this domain"):text.index("# Action catalogue")]
    assert "`payments-nsf-handling`" in index and "`payments-settlement-reconciliation`" not in index
    assert "related" not in index.lower()


# ---- record checks -------------------------------------------------------------------------------------------


@pytest.fixture
def schema(bundle):
    return reasoning.record_schema(bundle, [CHECK])


RESULTS = {"r1": {"findings": [{"check_id": CHECK}]}, "r2": {"cfs_invoice_number": NUMBER, "amount_due": "0",
                                                               "total": "61.50"}}


def test_valid_record_passes(schema, bundle):
    assert reasoning.check_record(record(GOOD), schema, RESULTS, bundle) == []


def test_invented_result_id_is_rejected(schema, bundle):
    errors = reasoning.check_record(record([cite("r9", "amount_due", "0")]), schema, RESULTS, bundle)
    assert any("r9, which no tool returned" in e for e in errors)


def test_wrong_amount_is_rejected(schema, bundle):
    errors = reasoning.check_record(record([cite("r2", "total", "60.00")]), schema, RESULTS, bundle)
    assert any("doesn't hold the quoted value" in e for e in errors)
    assert reasoning.check_record(record([cite("r2", "total", "61.5")]), schema, RESULTS, bundle) == []


def test_quoted_list_counts_only_when_it_matches_exactly(schema, bundle):
    results = {**RESULTS, "r3": {"invoices": [{"invoice_id": 1, "status": "PAID"}, {"invoice_id": 2, "status": "X"}]}}
    exact = '[{"status": "PAID", "invoice_id": 1}, {"invoice_id": 2, "status": "X"}]'
    altered = '[{"invoice_id": 1, "status": "PAID"}, {"invoice_id": 2, "status": "PAID"}]'
    assert reasoning.check_record(record([cite("r3", "invoices", exact)]), schema, results, bundle) == []
    errors = reasoning.check_record(record([cite("r3", "invoices", altered)]), schema, results, bundle)
    assert errors and "cite one field with its exact value, such as invoices.invoice_id" in errors[0]


def test_every_known_cause_needs_a_verdict(schema, bundle):
    missing = record(GOOD)
    missing["hypotheses"] = []
    errors = reasoning.check_record(missing, schema, RESULTS, bundle)
    assert any("no verdict on known cause cc-guard" in e for e in errors)


def test_hypothesis_must_name_its_cause_id(schema, bundle):
    unnamed = record(GOOD)
    unnamed["hypotheses"][0]["cause_id"] = None
    errors = reasoning.check_record(unnamed, schema, RESULTS, bundle)
    assert any(e.startswith("schema: hypotheses/0/cause_id") for e in errors)
    new = record(GOOD)
    new["hypotheses"].append({"check_id": CHECK, "cause_id": "none", "cause": "something else", "verdict": "unknown",
                              "evidence_for": [], "evidence_against": []})
    assert reasoning.check_record(new, schema, RESULTS, bundle) == []


def test_verdict_needs_its_evidence_and_must_agree_with_the_diagnosis(schema, bundle):
    no_evidence = record(GOOD)
    no_evidence["hypotheses"][0] |= {"verdict": "does_not_hold", "evidence_against": []}
    assert any("cite the evidence against it" in e
               for e in reasoning.check_record(no_evidence, schema, RESULTS, bundle))
    contradicts = record(GOOD)
    contradicts["hypotheses"][0] |= {"verdict": "unknown"}
    assert any("its verdict is holds" in e for e in reasoning.check_record(contradicts, schema, RESULTS, bundle))


def test_list_positions_in_a_path_name_one_element(schema, bundle):
    results = {**RESULTS, "r3": {"invoices": [{"invoice_id": 1, "status": "PAID"}, {"invoice_id": 2, "status": "X"}]}}
    for field in ("invoices.1.status", "invoices[1].status", "invoices.status"):
        assert reasoning.check_record(record([cite("r3", field, "X")]), schema, results, bundle) == [], field
    for field in ("invoices.0.status", "invoices[0].status", "invoices.2.status"):
        assert reasoning.check_record(record([cite("r3", field, "X")]), schema, results, bundle), field


def test_rejection_names_the_field_that_holds_the_quoted_value(schema, bundle):
    results = {**RESULTS, "r5": {"entries": [{"level": "INFO", "template": "pay_queue.cc_invoices_not_marked_paid"}]}}
    errors = reasoning.check_record(record([cite("r5", "entries", "pay_queue.cc_invoices_not_marked_paid")]),
                                    schema, results, bundle)
    assert errors and "that value is at entries.template; cite that field" in errors[0]
    fixed = record([cite("r5", "entries.template", "pay_queue.cc_invoices_not_marked_paid")])
    assert reasoning.check_record(fixed, schema, results, bundle) == []


def test_cause_from_another_check_or_unknown_action_is_rejected(schema, bundle):
    assert reasoning.check_record(record(GOOD, cause_id="skipped-with-warning"), schema, RESULTS, bundle)
    bad = record(GOOD) | {"proposed_actions": [{"action_id": "delete_everything", "parameters": [], "why": "",
                                                "verify": ""}]}
    assert any("schema" in e for e in reasoning.check_record(bad, schema, RESULTS, bundle))


def test_new_cause_and_not_settled(schema, bundle):
    new = record(GOOD) | {"diagnoses": [{"check_id": CHECK, "kind": "new", "cause_id": "none", "citations": GOOD,
                                         "new_cause": {"cause": "x", "confirm": "y"}}]}
    assert reasoning.check_record(new, schema, RESULTS, bundle) == []
    missing = record(GOOD) | {"diagnoses": [{"check_id": CHECK, "kind": "new", "cause_id": "none", "citations": GOOD}]}
    assert reasoning.check_record(missing, schema, RESULTS, bundle)
    unsettled = record(GOOD) | {"diagnoses": [{"check_id": CHECK, "kind": "not_settled", "cause_id": "none",
                                               "citations": []}]}
    assert reasoning.check_record(unsettled, schema, RESULTS, bundle) == []


def test_diagnosis_must_name_its_cause(schema, bundle):
    no_cause = record(GOOD)
    del no_cause["diagnoses"][0]["cause_id"]
    assert any("cause_id" in e for e in reasoning.check_record(no_cause, schema, RESULTS, bundle))
    new_with_known = record(GOOD) | {"diagnoses": [{"check_id": CHECK, "kind": "new", "cause_id": "cc-guard",
                                                    "citations": GOOD, "new_cause": {"cause": "x", "confirm": "y"}}]}
    assert any("unless kind is known" in e for e in reasoning.check_record(new_with_known, schema, RESULTS, bundle))


def test_markdown_around_identifiers_is_stripped_but_prose_is_kept(schema, bundle):
    dirty = record([cite("r2**", "amount_due**", "**0**")], cause_id="cc-guard**")
    dirty["uncertainty"] = "**none** known"
    clean, changed = reasoning.strip_markdown(dirty)
    assert changed and clean["uncertainty"] == "**none** known"
    assert reasoning.check_record(clean, schema, RESULTS, bundle) == []
    assert reasoning.check_record(dirty, schema, RESULTS, bundle)  # unstripped, it fails


def test_parameter_must_equal_its_citation(schema, bundle):
    action = {"action_id": "mark_invoices_paid", "why": "", "verify": "",
              "parameters": [{"name": "cfs_invoice_number", "value": "REG1", "citation": cite("r2", "cfs_invoice_number",
                                                                                              NUMBER)}]}
    errors = reasoning.check_record(record(GOOD) | {"proposed_actions": [action]}, schema, RESULTS, bundle)
    assert any("differs from its citation" in e for e in errors)


# ---- runtime -------------------------------------------------------------------------------------------------


def test_accepted_run_with_result_ids_and_path(db, bundle):
    model, seen = scripted(CFS, ("final", record(GOOD)))
    out = run(db, bundle, model)
    assert out.status == ACCEPTED and out.rejections == []
    assert [(p["result_id"], p["tool"]) for p in out.path] == [("r1", "get_case"), ("r2", "get_cfs_records")]
    assert out.provenance["bundle_hash"] == bundle.hash and out.provenance["model"] == MODEL
    assert "list_cases" not in {t.name for t in seen[0].function_tools}  # case tools only


def test_large_result_is_truncated_with_a_marker(db, bundle):
    cfg = AgentConfig(model=config().model, budgets=Budgets(), result_cap_chars=200)
    model, seen = scripted(CFS, ("final", record(GOOD)))
    out = run(db, bundle, model, cfg)
    assert out.path[0]["outcome"] == "truncated"  # the case itself is over 200 characters
    assert out.results["r1"]["entity"] == NUMBER  # the full result is kept for the citation checker


def test_run_notes_when_markdown_was_stripped(db, bundle):
    out = run(db, bundle, scripted(CFS, ("final", record([cite("r2**", "amount_due", "0**")])))[0])
    assert out.status == ACCEPTED and out.record["observations"][0]["citations"][0]["result_id"] == "r2"
    assert out.notes and "stripped" in out.notes[0]


def test_text_reply_then_record_uses_the_repair(db, bundle):
    out = run(db, bundle, scripted(CFS, ("text", "I think it is the guard"), ("final", record(GOOD)))[0])
    assert out.status == ACCEPTED


def test_text_then_rejected_record_goes_to_staff(db, bundle):
    out = run(db, bundle, scripted(CFS, ("text", "done"), ("final", record([cite("r9", "x", "1")])))[0])
    assert out.status == HANDED_TO_STAFF and len(out.rejections) == 1 and out.record is None


def test_rejected_twice_goes_to_staff_with_both_rejections(db, bundle):
    bad = record([cite("r2", "amount_due", "5")])
    out = run(db, bundle, scripted(CFS, ("final", bad), ("final", bad))[0])
    assert out.status == HANDED_TO_STAFF and len(out.rejections) == 2


def test_rejected_then_fixed_is_accepted(db, bundle):
    out = run(db, bundle, scripted(CFS, ("final", record([cite("r7", "amount_due", "0")])), ("final", record(GOOD)))[0])
    assert out.status == ACCEPTED and len(out.rejections) == 1


def test_bad_tool_call_doesnt_use_up_the_repair(db, bundle):
    unknown = ("tool", "final_answer", {"cause": "cc-guard"})
    out = run(db, bundle, scripted(CFS, unknown, ("final", record([cite("r7", "amount_due", "0")])),
                                   ("final", record(GOOD)))[0])
    assert out.status == ACCEPTED and len(out.rejections) == 1


def test_record_may_carry_its_own_path_which_is_dropped(db, bundle):
    out = run(db, bundle, scripted(CFS, ("final", record(GOOD) | {"investigation_path": [{"tool": "x"}]}))[0])
    assert out.status == ACCEPTED and "investigation_path" not in out.record


def test_repeating_call_hits_the_tool_call_limit(db, bundle):
    out = run(db, bundle, scripted(CFS)[0], config(tool_calls=3))
    assert out.status == HANDED_TO_STAFF and "budget" in out.reason
    assert [p["outcome"] for p in out.path if p["tool"] == "get_cfs_records"] == ["ok", "repeat", "repeat"]


def test_repeated_call_is_answered_from_the_earlier_result(db, bundle):
    again_case = ("tool", "get_case", {"case_id": 1, "purpose": "read it again"})
    model, seen = scripted(CFS, again_case, CFS, ("final", record(GOOD)))
    out = run(db, bundle, model)
    assert out.status == ACCEPTED and len(out.results) == 2  # r1 the case, r2 CFS; repeats add nothing
    assert [p["outcome"] for p in out.path] == ["ok", "ok", "repeat", "repeat"]
    store = CaseStore(db)
    assert [c["tool"] for c in store.tool_calls()] == ["get_case", "get_cfs_records"]  # the server was asked once
    store.close()


def test_call_for_another_case_is_refused(db, bundle):
    other = ("tool", "get_case", {"case_id": 2, "purpose": "look elsewhere"})
    out = run(db, bundle, scripted(other, CFS, ("final", record(GOOD)))[0])
    assert out.status == ACCEPTED and out.path[1]["outcome"] == "refused"


def test_case_that_isnt_open_is_refused(db, bundle):
    out = run(db, bundle, scripted(CFS)[0], case_id=99)
    assert out.status == REFUSED


def test_instructions_as_user_message_gives_the_same_calls(db, bundle):
    cfg = AgentConfig(model=config().model, budgets=Budgets(), instructions_as="user")
    a = run(db, bundle, scripted(CFS, ("final", record(GOOD)))[0])
    b = run(db, bundle, scripted(CFS, ("final", record(GOOD)))[0], cfg)
    assert [p["tool"] for p in a.path] == [p["tool"] for p in b.path] and b.status == ACCEPTED


def test_spans_carry_no_content(db, bundle):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    canary = "CANARY-PROMPT-7731"
    bad_call = ("tool", "get_cfs_records", {"case_id": 1, "cfs_invoice_number": "NOTONTHISCASE", "purpose": canary})
    run(db, bundle, scripted(bad_call, ("text", canary), ("final", record(GOOD)))[0], tracer_provider=provider)
    spans = exporter.get_finished_spans()
    assert spans
    dump = " ".join(str(dict(s.attributes or {})) + " ".join(str(dict(e.attributes or {})) for e in s.events)
                    for s in spans)
    for secret in (canary, NUMBER, "not on this case", "Investigate a case", '"amount_due": "0"'):
        assert secret not in dump, secret


def test_spans_carry_no_content_when_the_run_fails(db, bundle):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    canary = "CANARY-REJECTED-4410"
    bad = record([cite("r2", "amount_due", "5")]) | {"uncertainty": canary}
    out = run(db, bundle, scripted(CFS, ("final", bad), ("final", bad))[0], tracer_provider=provider)
    assert out.status == HANDED_TO_STAFF
    spans = exporter.get_finished_spans()
    dump = " ".join(str(dict(s.attributes or {})) + " ".join(str(dict(e.attributes or {})) for e in s.events)
                    for s in spans)
    assert spans and canary not in dump and "doesn't hold the quoted value" not in dump


# ---- knowledge fetches ------------------------------------------------------------------------------------------


def caps(**kw) -> AgentConfig:
    return AgentConfig(model=config().model, budgets=Budgets(), cloud_allowlist=config().cloud_allowlist, **kw)


def topic(name):
    return ("tool", "get_topic", {"name": name, "purpose": "how NSF handling works"})


def test_knowledge_tool_is_offered(db, bundle):
    model, seen = scripted(CFS, ("final", record(GOOD)))
    run(db, bundle, model)
    assert "get_topic" in {t.name for t in seen[0].function_tools}


def test_fetched_topic_is_knowledge_without_a_result_id(db, bundle):
    model, seen = scripted(topic("payments-nsf-handling"), CFS, ("final", record(GOOD)))
    out = run(db, bundle, model, config())
    assert out.status == ACCEPTED
    assert [(p["tool"], p["result_id"], p["outcome"]) for p in out.path] == [
        ("get_case", "r1", "ok"), ("get_topic", None, "ok"), ("get_cfs_records", "r2", "ok")]
    assert set(out.results) == {"r1", "r2"}
    assert out.usage["tool_calls"] == 2  # the fetch counts against the budget


def test_citation_to_a_fetched_topic_is_rejected(db, bundle):
    model, _ = scripted(topic("payments-nsf-handling"), ("final", record([cite("r2", "how_it_works", "x")])))
    out = run(db, bundle, model, config())
    assert out.status == HANDED_TO_STAFF
    assert any("r2, which no tool returned" in e for e in out.rejections[0])


@pytest.mark.parametrize("name", ["payments-settlement-reconciliation", "payments-primer", "investigate-case",
                                  "../../etc/passwd", "auth-orgs"])
def test_topic_outside_the_index_is_refused(db, bundle, name):
    model, _ = scripted(topic(name), ("final", record(GOOD)))
    out = run(db, bundle, model, config())
    assert [p["outcome"] for p in out.path if p["tool"] == "get_topic"] == ["refused"]
    assert set(out.results) == {"r1"}


def test_fetch_cap_and_knowledge_cap(db, bundle):
    model, _ = scripted(topic("payments-nsf-handling"), topic("payments-nsf-handling"), ("final", record(GOOD)))
    out = run(db, bundle, model, caps(max_topic_fetches=1))
    assert [p["outcome"] for p in out.path if p["tool"] == "get_topic"] == ["ok", "repeat"]
    model, _ = scripted(topic("payments-nsf-handling"), ("final", record(GOOD)))
    out = run(db, bundle, model, caps(max_topic_fetches=0))
    assert [p["outcome"] for p in out.path if p["tool"] == "get_topic"] == ["refused"]
    model, _ = scripted(topic("payments-nsf-handling"), ("final", record(GOOD)))
    out = run(db, bundle, model, caps(knowledge_cap_chars=100))
    assert [p["outcome"] for p in out.path if p["tool"] == "get_topic"] == ["refused"]


@pytest.mark.parametrize("kw", [{"max_topic_fetches": -1}, {"knowledge_cap_chars": 0}])
def test_bad_knowledge_caps_are_refused(kw):
    with pytest.raises(ConfigRefused):
        check_static(caps(**kw))


# ---- decision log -------------------------------------------------------------------------------------------------


def test_run_is_logged_and_anchored(db, bundle):
    model, _ = scripted(topic("payments-nsf-handling"), CFS, ("final", record(GOOD)))
    out = run(db, bundle, model, tracer_provider=TracerProvider())
    assert out.status == ACCEPTED
    log = DecisionLog.open(db)
    entries = [(e["kind"], e.get("tool")) for e in log.entries(run_id=out.run_id)]
    log.db.close()
    assert entries == [("agent_run_started", None), ("tool_call", "get_case"), ("model_call", None),
                       ("tool_call", "get_topic"), ("model_call", None), ("tool_call", "get_cfs_records"),
                       ("model_call", None), ("agent_run", None)]
    result = verify(db)
    assert result.ok and result.unanchored == 0
    log = DecisionLog.open(db)
    # The log holds hashes that link to the content kept with the run: each tool result and the record.
    server = [e for e in log.entries("tool_call", out.run_id) if e["tool"] != "get_topic"]
    assert [e["result_hash"] for e in server] == [digest(out.results[r]) for r in ("r1", "r2")]
    [end] = log.entries("agent_run", out.run_id)
    assert end["record_hash"] == digest(out.record)
    start = log.entries("agent_run_started", out.run_id)[0]
    assert start["trace_id"] and start["trace_id"] == end["trace_id"]
    text = json.dumps(log.entries())
    log.db.close()
    assert "how_it_works" not in text and "amount_due" not in text  # hashes and counts only, no content


def failing_on(kind):
    original = DecisionLog.append

    def append(self, k, *args, **kwargs):
        if k == kind:
            raise AuditUnavailable("decision log not written: OperationalError")
        return original(self, k, *args, **kwargs)
    return append


def test_log_failure_stops_the_run_before_the_next_model_call(db, bundle, monkeypatch):
    monkeypatch.setattr(DecisionLog, "append", failing_on("model_call"))
    model, seen = scripted(CFS, ("final", record(GOOD)))
    out = run(db, bundle, model)
    assert out.status == FAILED and out.record is None and "decision log" in out.reason
    assert len(seen) == 1  # the first reply couldn't be logged, so nothing more went to the model


def test_no_model_call_when_the_run_cant_be_logged(db, bundle, monkeypatch):
    monkeypatch.setattr(DecisionLog, "append", failing_on("agent_run_started"))
    model, seen = scripted(CFS, ("final", record(GOOD)))
    out = run(db, bundle, model)
    assert out.status == FAILED and seen == []


def test_knowledge_fetch_that_cant_be_logged_stops_the_run(db, bundle, monkeypatch):
    original = DecisionLog.append

    def append(self, kind, run_id, body, *args, **kwargs):
        if body.get("tool") == "get_topic":
            raise AuditUnavailable("decision log not written: OperationalError")
        return original(self, kind, run_id, body, *args, **kwargs)
    monkeypatch.setattr(DecisionLog, "append", append)
    model, seen = scripted(topic("payments-nsf-handling"), CFS, ("final", record(GOOD)))
    out = run(db, bundle, model)
    assert out.status == FAILED and len(seen) == 1


def test_output_instructions_show_the_record_not_the_schema_frame(bundle):
    from core import agent_context, reasoning
    schema = reasoning.record_schema(bundle, [CHECK])
    template = agent_context.output_template(schema)
    text = template.format(schema='{"type": "object"}')  # how Pydantic AI fills it
    assert "it is not the answer" in text and '{"type": "object"}' in text
    skeleton = text[text.index("{\n"):text.index("\n}") + 2]
    assert list(json.loads(skeleton.replace("[ ... ]", "[]").replace('"..."', '""')
                           .replace("{ ... }", "{}"))) == list(schema["properties"])


def test_a_quoted_null_matches_only_a_null_field(schema, bundle):
    results = {**RESULTS, "r3": {"invoices": [{"invoice_id": 2, "refund": None, "paid": "0"}]}}
    assert reasoning.check_record(record([cite("r3", "invoices.0.refund", None)]), schema, results, bundle) == []
    errors = reasoning.check_record(record([cite("r3", "invoices.0.paid", None)]), schema, results, bundle)
    assert any("doesn't hold the quoted value" in e for e in errors)


def test_numbers_and_booleans_are_cited_as_the_result_holds_them(schema, bundle):
    results = {**RESULTS, "r3": {"invoices": [{"invoice_id": 11919233, "refunded": True, "total": "30.00"}]}}
    ok = [cite("r3", "invoices.0.invoice_id", 11919233), cite("r3", "invoices.0.refunded", True),
          cite("r3", "invoices.0.total", 30)]
    assert reasoning.check_record(record(ok), schema, results, bundle) == []
    errors = reasoning.check_record(record([cite("r3", "invoices.0.refunded", False)]), schema, results, bundle)
    assert any("doesn't hold the quoted value" in e for e in errors)


def test_schema_errors_dont_hide_the_other_problems(schema, bundle):
    bad = record([cite("r2", "amount_due", "0"), cite("r2", "total", {"amount": "61.50"})])  # an object isn't a cited value
    bad["hypotheses"] = []  # and the known cause has no verdict
    errors = reasoning.check_record(bad, schema, RESULTS, bundle)
    assert any(e.startswith("schema:") for e in errors)
    assert any("no verdict on known cause cc-guard" in e for e in errors)


def test_a_record_too_broken_to_read_gets_its_schema_errors_only(schema, bundle):
    errors = reasoning.check_record({"observations": "none"}, schema, RESULTS, bundle)
    assert errors and all(e.startswith("schema:") for e in errors)


def test_every_check_in_the_case_needs_a_diagnosis(bundle):
    both = reasoning.record_schema(bundle, [CHECK, "no-nsf-on-refunded-invoice"])
    errors = reasoning.check_record(record(GOOD), both, RESULTS, bundle)  # diagnoses only CHECK
    assert errors == ["diagnoses: no diagnosis for no-nsf-on-refunded-invoice; add one, with kind not_settled if "
                      "the evidence can't settle it"]


def test_a_list_may_be_quoted_whole_only_exactly(schema, bundle):
    results = {**RESULTS, "r3": {"nsf_invoice_ids": [11919233]}}
    assert reasoning.check_record(record([cite("r3", "nsf_invoice_ids", [11919233])]), schema, results, bundle) == []
    errors = reasoning.check_record(record([cite("r3", "nsf_invoice_ids", [11868556])]), schema, results, bundle)
    assert any("doesn't hold the quoted value" in e for e in errors)
