"""Read-only payments sources behind one interface. The fixture source replays curated evidence offline."""

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Protocol

from core.detectors import SourceUnavailable

from payments.records import (
    AppliedCredit,
    CfsInvoice,
    Invoice,
    InvoiceReference,
    LogEntry,
    NsfRecord,
    PaymentRecord,
    SettlementFile,
    SettlementRow,
)


class PaymentsSource(Protocol):
    def settlement_file(self, key: str) -> SettlementFile: ...
    def rows(self, file_key: str) -> list[SettlementRow]: ...
    def history(self, cfs_invoice_number: str) -> list[SettlementRow]: ...
    def invoices_on(self, cfs_invoice_number: str) -> list[tuple[Invoice, InvoiceReference]]: ...
    def cfs_invoice(self, cfs_invoice_number: str) -> CfsInvoice | None: ...
    def applied_credits(self, cfs_invoice_number: str) -> list[AppliedCredit]: ...
    def nsf_records(self, cfs_invoice_number: str) -> list[NsfRecord]: ...
    def payments(self, cfs_invoice_number: str) -> list[PaymentRecord]: ...
    def log_entries(self, file_key: str) -> list[LogEntry]: ...
    def credit_card_guard_candidates(self) -> list[str]: ...


def _dec(v) -> Decimal | None:
    return None if v is None else Decimal(str(v))


def _date(v) -> date | None:
    return None if v is None else date.fromisoformat(v)


def _dt(v) -> datetime | None:
    return None if v is None else datetime.fromisoformat(v)


class FixtureSource:
    """Curated evidence from a JSON fixture (evals/fixtures). Values come from real incidents; unknowns stay null."""

    def __init__(self, path: Path):
        data = json.loads(path.read_text(encoding="utf-8"))
        self.meta = {k: data[k] for k in ("incident", "provenance") if k in data}
        self.name = f"fixture:{data.get('incident', path.stem)}"
        # What a detector run over this fixture uses: its point in time and its settlement files as new input.
        self.as_of = datetime.fromisoformat(data["as_of"])
        self.new_input = {"files": [f["key"] for f in data["files"]]}
        self._files = {
            f["key"]: SettlementFile(f["key"], f["processed"], _dt(f.get("processed_on"))) for f in data["files"]
        }
        self._rows = [
            SettlementRow(
                file=r["file"],
                record_type=r["record_type"],
                source_txn=r.get("source_txn"),
                target_type=r["target_type"],
                target_number=r["target_number"],
                target_status=r.get("target_status"),
                application_amount=_dec(r.get("application_amount")),
                application_date=_date(r.get("application_date")),
                application_id=r.get("application_id"),
            )
            for r in data["settlement_rows"]
        ]
        self._invoices = {
            i["id"]: Invoice(
                i["id"], i["account"], i["payment_method"], i["status"], _dec(i["total"]), _dec(i.get("paid")),
                _dec(i.get("refund")),
            )
            for i in data["invoices"]
        }
        self._refs = [InvoiceReference(r["invoice_id"], r["cfs_invoice_number"], r["status"]) for r in data["references"]]
        self._cfs = {c["number"]: CfsInvoice(c["number"], _dec(c.get("total")), _dec(c["amount_due"])) for c in data["cfs_invoices"]}
        self._applied = [
            AppliedCredit(a.get("application_id"), a["credit_memo"], a["invoice_id"], _dec(a["amount"]))
            for a in data.get("applied_credits", [])
        ]
        self._nsf = [NsfRecord(n["cfs_invoice_number"], n["invoice_id"]) for n in data.get("nsf_records", [])]
        self._payments = [PaymentRecord(p["cfs_invoice_number"], p["status"]) for p in data.get("payments", [])]
        self._logs = [
            LogEntry(l["template"], l["level"], l.get("file"), l.get("invoice_number"), l.get("receipt_number"), _dt(l.get("at")))
            for l in data.get("log_entries", [])
        ]
        self.unavailable: set[str] = set()  # tests can mark a source as down, e.g. {"cfs"}

    def settlement_file(self, key: str) -> SettlementFile:
        return self._files[key]

    def rows(self, file_key: str) -> list[SettlementRow]:
        return [r for r in self._rows if r.file == file_key]

    def history(self, cfs_invoice_number: str) -> list[SettlementRow]:
        rows = [r for r in self._rows if r.target_number == cfs_invoice_number]
        return sorted(rows, key=lambda r: (r.application_date or date.min))

    def invoices_on(self, cfs_invoice_number: str) -> list[tuple[Invoice, InvoiceReference]]:
        return [(self._invoices[r.invoice_id], r) for r in self._refs if r.cfs_invoice_number == cfs_invoice_number]

    def cfs_invoice(self, cfs_invoice_number: str) -> CfsInvoice | None:
        if "cfs" in self.unavailable:
            raise SourceUnavailable("cfs")
        return self._cfs.get(cfs_invoice_number)

    def applied_credits(self, cfs_invoice_number: str) -> list[AppliedCredit]:
        ids = {inv.id for inv, _ in self.invoices_on(cfs_invoice_number)}
        return [a for a in self._applied if a.invoice_id in ids]

    def nsf_records(self, cfs_invoice_number: str) -> list[NsfRecord]:
        return [n for n in self._nsf if n.cfs_invoice_number == cfs_invoice_number]

    def payments(self, cfs_invoice_number: str) -> list[PaymentRecord]:
        return [p for p in self._payments if p.cfs_invoice_number == cfs_invoice_number]

    def log_entries(self, file_key: str) -> list[LogEntry]:
        return [l for l in self._logs if l.file == file_key]

    def credit_card_guard_candidates(self) -> list[str]:
        numbers = []
        for number in sorted({r.cfs_invoice_number for r in self._refs}):
            pairs = self.invoices_on(number)
            has_cc_active = any(i.payment_method == "CC" and r.status == "ACTIVE" for i, r in pairs)
            unsettled_other = any(i.payment_method != "CC" and i.status not in {"PAID", "CREDITED"} for i, _ in pairs)
            if has_cc_active and unsettled_other:
                numbers.append(number)
        return numbers
