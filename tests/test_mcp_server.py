"""Payments MCP server: pinned revision, strict typed tools, case scope, cap, and a log entry before every result."""

from __future__ import annotations

import sys

import anyio
import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters
from mcp.shared.exceptions import MCPError
from mcp_types.jsonrpc import UNSUPPORTED_PROTOCOL_VERSION

from core.cases import CaseStore
from core.detectors import run_detector
from payments.detectors import DETECTORS
from payments.mcp_server import PINNED_REVISION, build_server
from payments.sources import FixtureSource
from tests.conftest import FIXTURE, REPO

CMAP_FILE = "settlement file with the CMAP (name not recorded)"
NUMBER = "REG11868556"
TOOLS = {"list_cases", "get_case", "get_invoice_evidence", "get_cfs_records", "get_settlement_rows",
         "search_pay_queue_logs"}


@pytest.fixture
def store(tmp_path, bundle, as_of):
    s = CaseStore(tmp_path / "cases.db")
    for check in ("cfs-paid-means-paydb-paid", "no-nsf-on-refunded-invoice"):
        result = run_detector(DETECTORS[check], bundle, FixtureSource(FIXTURE), as_of, {"files": [CMAP_FILE]})
        s.record(result)
    yield s
    s.close()


@pytest.fixture
def case_id(store):
    return store.list_cases("payments")[0]["id"]


def call(server, tool, args, mode="auto"):
    async def go():
        async with Client(server, mode=mode) as client:
            return await client.call_tool(tool, args)
    return anyio.run(go)


def server_for(store, cap=30, source=None):
    return build_server(store, source or FixtureSource(FIXTURE), "test-client", "run-1", cap)


def test_tools_are_strict_typed_and_only_the_case_tools(store):
    async def go():
        async with Client(server_for(store)) as client:
            assert client.protocol_version == PINNED_REVISION
            return (await client.list_tools()).tools, (await client.list_prompts()).prompts
    tools, prompts = anyio.run(go)
    assert {t.name for t in tools} == TOOLS
    assert prompts == []
    for t in tools:
        assert t.input_schema["additionalProperties"] is False
        assert t.output_schema is not None
        if t.name != "list_cases":
            assert {"case_id", "purpose"} <= set(t.input_schema["required"])


def test_get_case_returns_findings_and_no_knowledge(store, case_id):
    result = call(server_for(store), "get_case", {"case_id": case_id, "purpose": "see the findings"})
    assert not result.is_error
    case = result.structured_content
    assert case["entity"] == NUMBER
    assert {f["check_id"] for f in case["findings"]} == {"cfs-paid-means-paydb-paid", "no-nsf-on-refunded-invoice"}
    assert all(f["evidence"] for f in case["findings"])
    assert case["provenance"]["source"] == "fixture:REG11868556"
    text = str(case)
    assert "how_it_works" not in text and "causes" not in text


def test_evidence_tools_return_curated_fields(store, case_id):
    server = server_for(store)
    base = {"case_id": case_id, "cfs_invoice_number": NUMBER, "purpose": "check the invoices"}
    inv = call(server, "get_invoice_evidence", base).structured_content
    assert {i["payment_method"] for i in inv["invoices"]} == {"PAD", "CC"}
    assert inv["provenance"]["contract"] == "payments.paydb.v1"
    cfs = call(server, "get_cfs_records", base).structured_content
    assert cfs["found"] and cfs["amount_due"] == "0"
    rows = call(server, "get_settlement_rows", {**base, "from_date": "2026-09-01", "to_date": "2026-09-30"})
    assert [r["record_type"] for r in rows.structured_content["rows"]] == ["ADJS", "CMAP"]
    logs = call(server, "search_pay_queue_logs", base).structured_content
    assert [e["template"] for e in logs["entries"]] == ["pay_queue.cc_invoices_not_marked_paid"]


@pytest.mark.parametrize("extra", [{"note": "x"}, {"password": "hunter2"}, {"sql": "select 1"}])
def test_unknown_property_is_rejected(store, case_id, extra):
    result = call(server_for(store), "get_case", {"case_id": case_id, "purpose": "p", **extra})
    assert result.is_error and "unknown property" in result.content[0].text
    [entry] = store.tool_calls()
    assert (entry["tool"], entry["outcome"], entry["caller"]) == ("get_case", "refused", "test-client")
    assert "hunter2" not in result.content[0].text + str(entry)


def test_bad_date_is_rejected_without_echoing_it(store, case_id):
    result = call(server_for(store), "get_settlement_rows",
                  {"case_id": case_id, "cfs_invoice_number": NUMBER, "from_date": "hunter2", "to_date": "2026-09-30",
                   "purpose": "p"})
    assert result.is_error and "from_date" in result.content[0].text
    assert "hunter2" not in result.content[0].text + str(store.tool_calls())


def test_unknown_tool_is_refused_and_logged(store):
    assert call(server_for(store), "run_sql", {"q": "select 1"}).is_error
    [entry] = store.tool_calls()
    assert (entry["tool"], entry["reason"]) == ("run_sql", "unknown tool")


def test_purpose_is_required(store, case_id):
    assert call(server_for(store), "get_case", {"case_id": case_id}).is_error


def test_unknown_case_is_refused_and_logged(store):
    result = call(server_for(store), "get_case", {"case_id": 999, "purpose": "p"})
    assert result.is_error and "unknown case" in result.content[0].text
    [entry] = store.tool_calls()
    assert (entry["outcome"], entry["reason"], entry["caller"]) == ("refused", "unknown case", "test-client")


def test_number_from_another_case_is_refused(store, case_id):
    result = call(server_for(store), "get_cfs_records",
                  {"case_id": case_id, "cfs_invoice_number": "NOTONTHISCASE", "purpose": "p"})
    assert result.is_error and result.structured_content is None
    assert store.tool_calls()[-1]["outcome"] == "refused"


def test_call_cap_per_case(store, case_id):
    server = server_for(store, cap=2)
    args = {"case_id": case_id, "purpose": "p"}
    assert not call(server, "get_case", args).is_error
    assert not call(server, "get_case", args).is_error
    third = call(server, "get_case", args)
    assert third.is_error and "cap" in third.content[0].text


def test_every_result_is_logged_before_return(store, case_id):
    call(server_for(store), "get_case", {"case_id": case_id, "purpose": "see the findings"})
    [entry] = store.tool_calls()
    assert entry["outcome"] == "ok" and entry["purpose"] == "see the findings" and entry["result_hash"]
    with pytest.raises(Exception):
        store.db.execute("UPDATE audit_log SET body = '{}'")


def test_no_data_when_the_log_cant_be_written(store, case_id, monkeypatch):
    def broken(entry):
        raise OSError("log unavailable")
    monkeypatch.setattr(store, "log_tool_call", broken)
    result = call(server_for(store), "get_cfs_records",
                  {"case_id": case_id, "cfs_invoice_number": NUMBER, "purpose": "p"})
    assert result.is_error and result.structured_content is None


def test_source_down_is_a_tool_error(store, case_id):
    source = FixtureSource(FIXTURE)
    source.unavailable.add("cfs")
    result = call(server_for(store, source=source), "get_cfs_records",
                  {"case_id": case_id, "cfs_invoice_number": NUMBER, "purpose": "p"})
    assert result.is_error and "source unavailable: cfs" in result.content[0].text
    assert store.tool_calls()[-1]["outcome"] == "error"


def test_older_revision_is_refused(store):
    with pytest.raises(BaseException) as exc:
        call(server_for(store), "list_cases", {}, mode="legacy")
    error = exc.value
    while isinstance(error, BaseExceptionGroup):  # the client's task group wraps the handshake failure
        error = error.exceptions[0]
    assert isinstance(error, MCPError) and error.code == UNSUPPORTED_PROTOCOL_VERSION
    assert store.tool_calls() == []


def test_stdio_server_end_to_end(store, case_id, tmp_path):
    store.close()
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "payments.mcp_server", "--case-store", str(tmp_path / "cases.db"), "--fixture", str(FIXTURE),
              "--caller", "stdio-test", "--run-id", "run-stdio"],
        cwd=str(REPO),
    )

    async def go():
        async with Client(params) as client:
            return client.protocol_version, await client.call_tool("get_case", {"case_id": case_id, "purpose": "p"})
    version, result = anyio.run(go)
    assert version == PINNED_REVISION and not result.is_error
    check = CaseStore(tmp_path / "cases.db")
    assert [(c["caller"], c["run_id"]) for c in check.tool_calls()] == [("stdio-test", "run-stdio")]
    check.close()


@pytest.mark.parametrize("from_date, to_date", [("2026-09-30", "2026-09-01"), ("2025-01-01", "2026-09-30")])
def test_settlement_range_must_run_forward_and_stay_within_366_days(store, case_id, from_date, to_date):
    result = call(server_for(store), "get_settlement_rows", {"case_id": case_id, "cfs_invoice_number": NUMBER,
                                                             "from_date": from_date, "to_date": to_date, "purpose": "p"})
    assert result.is_error and "366 days" in result.content[0].text
