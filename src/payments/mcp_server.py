"""The payments MCP server: read-only, case-scoped tools returning curated case data and evidence.

Run over stdio, one process per agent run:
    payments-mcp --case-store cases.db --fixture domains/payments/evals/fixtures/reg11868556.json \
        --caller investigator-agent [--run-id ID] [--call-cap N]

A case's entity is a CFS invoice number; every tool that takes a number checks it is the case's. Knowledge
topics are never returned here: the agent runtime loads them from the bundle.
"""

from __future__ import annotations

import argparse
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated, Any

import jsonschema
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import MCPError
from mcp_types import CallToolResult, TextContent
from mcp_types.jsonrpc import UNSUPPORTED_PROTOCOL_VERSION
from pydantic import BaseModel, ConfigDict, Field

from core.cases import CaseStore
from core.tool_guard import DEFAULT_CALL_CAP, CaseGuard, Refused
from payments.sources import FixtureSource, PaymentsSource

DOMAIN = "payments"
PINNED_REVISION = "2026-07-28"
MAX_WINDOW_DAYS = 366


# ---- server profile: one pinned revision, strict arguments ------------------------------------------------------


class PinnedRevision:
    """Refuse the initialize handshake (every revision before 2026-07-28) and any other revision."""

    async def __call__(self, ctx, call_next):
        if ctx.request_id is not None and (ctx.method == "initialize" or ctx.protocol_version != PINNED_REVISION):
            raise MCPError(code=UNSUPPORTED_PROTOCOL_VERSION, message=f"this server serves MCP {PINNED_REVISION} only",
                           data={"supported": [PINNED_REVISION]})
        return await call_next(ctx)


class StrictArguments:
    """Validate tools/call arguments against the tool's input schema (unknown properties and formats included),
    which the SDK doesn't do itself, and log every rejection. The error and the log name fields, never values."""

    def __init__(self, server: MCPServer, guard: CaseGuard):
        self.server, self.guard = server, guard

    async def __call__(self, ctx, call_next):
        if ctx.method != "tools/call" or not ctx.params:
            return await call_next(ctx)
        name, args = ctx.params.get("name", ""), ctx.params.get("arguments") or {}
        schema = self.server._tool_input_schema(name)
        if schema is None:
            return self._reject(name, args, "unknown tool")
        validator = jsonschema.Draft202012Validator(schema, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER)
        errors = list(validator.iter_errors(args))
        if errors:
            return self._reject(name, args, f"invalid arguments: {sorted({_field(e) for e in errors})}")
        return await call_next(ctx)

    def _reject(self, name: str, args: Any, reason: str) -> CallToolResult:
        self.guard.refuse_arguments(name, args, reason)  # raises if the log can't be written
        return CallToolResult(content=[TextContent(type="text", text=reason)], is_error=True)


def _field(error: jsonschema.ValidationError) -> str:
    if error.path:
        return ".".join(map(str, error.path))
    return {"additionalProperties": "unknown property", "required": "missing required property"}.get(
        error.validator, error.validator)


CaseId = Annotated[int, Field(ge=1, description="The case ID from list_cases.")]
Purpose = Annotated[str, Field(min_length=1, max_length=200, description="Why you need this, in one sentence.")]
CfsNumber = Annotated[str, Field(pattern=r"^[A-Z0-9]{1,20}$", description="A CFS invoice number on the case.")]


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Provenance(_Out):
    source: str
    contract: str
    read_at: str


class CaseSummary(_Out):
    case_id: int
    entity: str
    status: str
    checks: list[str]


class CaseList(_Out):
    cases: list[CaseSummary]
    provenance: Provenance


class FindingOut(_Out):
    check_id: str
    status: str
    first_seen: str
    last_seen: str
    evidence: dict[str, Any] | None


class CaseOut(_Out):
    case_id: int
    entity: str
    status: str
    findings: list[FindingOut]
    provenance: Provenance


class InvoiceOut(_Out):
    invoice_id: int
    account: str
    payment_method: str
    status: str
    total: str
    paid: str | None
    refund: str | None
    reference_status: str


class AppliedCreditOut(_Out):
    application_id: int | None
    credit_memo: str
    invoice_id: int
    amount: str


class InvoiceEvidence(_Out):
    cfs_invoice_number: str
    invoices: list[InvoiceOut]
    applied_credits: list[AppliedCreditOut]
    nsf_invoice_ids: list[int]
    payment_statuses: list[str]
    provenance: Provenance


class CfsRecords(_Out):
    cfs_invoice_number: str
    found: bool
    total: str | None
    amount_due: str | None
    provenance: Provenance


class SettlementRowOut(_Out):
    file: str
    file_processed: bool
    record_type: str
    source_txn: str | None
    target_type: str
    target_status: str | None
    application_amount: str | None
    application_date: str | None
    application_id: int | None


class SettlementRows(_Out):
    cfs_invoice_number: str
    from_date: str
    to_date: str
    rows: list[SettlementRowOut]
    provenance: Provenance


class LogEntryOut(_Out):
    template: str
    level: str
    file: str | None
    invoice_number: str | None
    receipt_number: str | None
    at: str | None


class PayQueueLogs(_Out):
    cfs_invoice_number: str
    entries: list[LogEntryOut]
    provenance: Provenance


def _s(value: Any) -> str | None:
    return None if value is None else str(value)


def build_server(store: CaseStore, source: PaymentsSource, caller: str, run_id: str,
                 call_cap: int = DEFAULT_CALL_CAP):
    guard = CaseGuard(store, DOMAIN, caller, run_id, call_cap)
    source_name = getattr(source, "name", type(source).__name__)
    # No prompts, resources, sampling or subscriptions: tools only.
    server = MCPServer("payments", instructions="Read-only, case-scoped payments evidence. Every call is logged.",
                       subscriptions=False)
    server._lowlevel_server.middleware.extend([PinnedRevision(), StrictArguments(server, guard)])

    def guarded(tool, case_id, purpose, args, fn):
        try:
            return guard.call(tool, case_id, purpose, args, fn)
        except Refused as exc:
            raise ToolError(str(exc)) from None

    def prov(contract: str) -> Provenance:
        return Provenance(source=source_name, contract=contract, read_at=datetime.now(UTC).isoformat())

    def own_number(case: dict[str, Any], number: str) -> None:
        if number != case["entity"]:
            raise Refused("that CFS invoice number is not on this case")

    @server.tool()
    async def list_cases(status: Annotated[str, Field(pattern="^(open|resolved)$")] = "open") -> CaseList:
        """Payments cases with their failed checks, open by default."""
        def run(_):
            cases = store.list_cases(DOMAIN, status=status)
            return CaseList(cases=[CaseSummary(case_id=c["id"], entity=c["entity"], status=c["status"],
                                               checks=[f["check_id"] for f in c["findings"]]) for c in cases],
                            provenance=prov("case-store"))
        return guarded("list_cases", None, None, {"status": status}, run)

    @server.tool()
    async def get_case(case_id: CaseId, purpose: Purpose) -> CaseOut:
        """The case and its findings: check, status, and the evidence the detector saw."""
        def run(case):
            return CaseOut(case_id=case["id"], entity=case["entity"], status=case["status"],
                           findings=[FindingOut(check_id=f["check_id"], status=f["status"],
                                                first_seen=f["first_seen"], last_seen=f["last_seen"],
                                                evidence=f["evidence"]["content"] if f["evidence"] else None)
                                     for f in case["findings"]],
                           provenance=prov("case-store"))
        return guarded("get_case", case_id, purpose, {"case_id": case_id}, run)

    @server.tool()
    async def get_invoice_evidence(case_id: CaseId, cfs_invoice_number: CfsNumber, purpose: Purpose) -> InvoiceEvidence:
        """pay-db for one CFS invoice number: invoices with their reference status, applied credits, NSF records
        and payment statuses."""
        def run(case):
            own_number(case, cfs_invoice_number)
            pairs = source.invoices_on(cfs_invoice_number)
            return InvoiceEvidence(
                cfs_invoice_number=cfs_invoice_number,
                invoices=[InvoiceOut(invoice_id=i.id, account=i.account, payment_method=i.payment_method,
                                     status=i.status, total=str(i.total), paid=_s(i.paid), refund=_s(i.refund),
                                     reference_status=r.status) for i, r in pairs],
                applied_credits=[AppliedCreditOut(application_id=a.application_id, credit_memo=a.credit_memo,
                                                  invoice_id=a.invoice_id, amount=str(a.amount))
                                 for a in source.applied_credits(cfs_invoice_number)],
                nsf_invoice_ids=[n.invoice_id for n in source.nsf_records(cfs_invoice_number)],
                payment_statuses=[p.status for p in source.payments(cfs_invoice_number)],
                provenance=prov("payments.paydb.v1"))
        return guarded("get_invoice_evidence", case_id, purpose,
                          {"case_id": case_id, "cfs_invoice_number": cfs_invoice_number}, run)

    @server.tool()
    async def get_cfs_records(case_id: CaseId, cfs_invoice_number: CfsNumber, purpose: Purpose) -> CfsRecords:
        """The CFS invoice for one number: total and amount due, as CFS shows it."""
        def run(case):
            own_number(case, cfs_invoice_number)
            cfs = source.cfs_invoice(cfs_invoice_number)
            return CfsRecords(cfs_invoice_number=cfs_invoice_number, found=cfs is not None,
                              total=_s(cfs and cfs.total), amount_due=_s(cfs and cfs.amount_due),
                              provenance=prov("payments.cfs.v1"))
        return guarded("get_cfs_records", case_id, purpose,
                          {"case_id": case_id, "cfs_invoice_number": cfs_invoice_number}, run)

    @server.tool()
    async def get_settlement_rows(case_id: CaseId, cfs_invoice_number: CfsNumber, from_date: date, to_date: date,
                            purpose: Purpose) -> SettlementRows:
        """Settlement file rows for one number applied between two dates (inclusive), oldest first. Rows whose
        application date wasn't recorded are included."""
        def run(case):
            own_number(case, cfs_invoice_number)
            if to_date < from_date or (to_date - from_date).days > MAX_WINDOW_DAYS:
                raise Refused(f"the date range must run forward and span at most {MAX_WINDOW_DAYS} days")
            rows = [r for r in source.history(cfs_invoice_number)
                    if r.application_date is None or from_date <= r.application_date <= to_date]
            return SettlementRows(
                cfs_invoice_number=cfs_invoice_number, from_date=from_date.isoformat(), to_date=to_date.isoformat(),
                rows=[SettlementRowOut(file=r.file, file_processed=source.settlement_file(r.file).processed,
                                       record_type=r.record_type, source_txn=r.source_txn,
                                       target_type=r.target_type, target_status=r.target_status,
                                       application_amount=_s(r.application_amount),
                                       application_date=_s(r.application_date), application_id=r.application_id)
                      for r in rows],
                provenance=prov("payments.settlement.v1"))
        return guarded("get_settlement_rows", case_id, purpose,
                          {"case_id": case_id, "cfs_invoice_number": cfs_invoice_number,
                           "from_date": from_date.isoformat(), "to_date": to_date.isoformat()}, run)

    @server.tool()
    async def search_pay_queue_logs(case_id: CaseId, cfs_invoice_number: CfsNumber, purpose: Purpose) -> PayQueueLogs:
        """Allowlisted pay-queue log entries from the settlement files that touched this number: entries about the
        number itself and file-level entries. Template names only, never message text."""
        def run(case):
            own_number(case, cfs_invoice_number)
            files = list(dict.fromkeys(r.file for r in source.history(cfs_invoice_number)))
            entries = [e for f in files for e in source.log_entries(f)
                       if e.invoice_number in (None, cfs_invoice_number)]
            return PayQueueLogs(cfs_invoice_number=cfs_invoice_number,
                                entries=[LogEntryOut(template=e.template, level=e.level, file=e.file,
                                                     invoice_number=e.invoice_number,
                                                     receipt_number=e.receipt_number, at=_s(e.at))
                                         for e in entries],
                                provenance=prov("payments.logs.v1"))
        return guarded("search_pay_queue_logs", case_id, purpose,
                          {"case_id": case_id, "cfs_invoice_number": cfs_invoice_number}, run)

    for tool in server._tool_manager.list_tools():  # the SDK leaves input schemas open; close them
        tool.parameters["additionalProperties"] = False
    # Tools are async: one client per process, and the case store's SQLite connection stays on one thread.
    return server


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="payments-mcp", description=__doc__.splitlines()[0])
    parser.add_argument("--case-store", required=True, type=Path)
    parser.add_argument("--fixture", required=True, type=Path, help="offline evidence; TEST sources come later")
    parser.add_argument("--caller", required=True, help="the client identity, e.g. investigator-agent")
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--call-cap", type=int, default=DEFAULT_CALL_CAP)
    args = parser.parse_args(argv)
    if not args.case_store.exists():
        parser.error(f"case store {args.case_store} doesn't exist")
    server = build_server(CaseStore(args.case_store), FixtureSource(args.fixture), args.caller,
                          args.run_id or str(uuid.uuid4()), args.call_cap)
    server.run("stdio")


if __name__ == "__main__":
    main()
