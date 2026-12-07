"""Curated payments records: only allowlisted, typed fields (payments.*.v1 contracts). No free text, account IDs as tokens."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

# Settlement record types and target statuses, as pay-queue spells them.
PADP, PADR, PAYR, CMAP = "PADP", "PADR", "PAYR", "CMAP"
PAD_TYPES = {PADP, PADR, PAYR}
FULLY_PAID, PARTIALLY_PAID, NOT_PAID = "fully paid", "partially paid", "not paid"

SETTLED = {"PAID", "CREDITED"}


@dataclass(frozen=True)
class Invoice:
    id: int
    account: str  # pseudonym, e.g. ACCT_1
    payment_method: str  # PAD, CC, DIRECT_PAY, ONLINE_BANKING, ...
    status: str
    total: Decimal
    paid: Decimal | None
    refund: Decimal | None


@dataclass(frozen=True)
class InvoiceReference:
    invoice_id: int
    cfs_invoice_number: str
    status: str  # ACTIVE, COMPLETED, CANCELLED


def invoice_view(invoice: Invoice, reference: InvoiceReference) -> dict[str, Any]:
    """One invoice with its reference's status, as tools and case evidence show it."""
    return {"invoice_id": invoice.id, "account": invoice.account, "payment_method": invoice.payment_method,
            "status": invoice.status, "total": str(invoice.total), "paid": text(invoice.paid),
            "refund": text(invoice.refund), "reference_status": reference.status}


def text(value: Any) -> str | None:
    return None if value is None else str(value)


@dataclass(frozen=True)
class CfsInvoice:
    number: str
    total: Decimal | None
    amount_due: Decimal


@dataclass(frozen=True)
class SettlementFile:
    key: str  # file name, or a fixture label when the real name wasn't recorded
    processed: bool  # pay-queue finished it (cas_settlements.processed_on set)
    processed_on: datetime | None


@dataclass(frozen=True)
class SettlementRow:
    file: str  # SettlementFile.key
    record_type: str
    source_txn: str | None
    target_type: str  # INV or RECEIPT
    target_number: str  # CFS invoice number for INV targets
    target_status: str | None  # None when the incident record didn't capture it
    application_amount: Decimal | None
    application_date: date | None
    application_id: int | None

    @property
    def status(self) -> str:
        return (self.target_status or "").strip().lower()


@dataclass(frozen=True)
class AppliedCredit:
    application_id: int | None
    credit_memo: str
    invoice_id: int
    amount: Decimal


@dataclass(frozen=True)
class NsfRecord:
    cfs_invoice_number: str
    invoice_id: int


@dataclass(frozen=True)
class PaymentRecord:
    cfs_invoice_number: str
    status: str  # COMPLETED, FAILED, ...


@dataclass(frozen=True)
class LogEntry:
    """A pay-queue log line that matched an allowlisted template (payments.logs.v1); never the message text."""

    template: str
    level: str  # INFO, WARNING, ERROR
    file: str | None
    invoice_number: str | None
    receipt_number: str | None
    at: datetime | None
