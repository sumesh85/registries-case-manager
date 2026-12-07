"""Payments detectors: one plain function pair per check, sharing small helpers.

They only detect that a check fails and return the evidence they saw. The agent diagnoses the cause.
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any

from core.detectors import Detector, RunContext
from payments.records import (
    CMAP,
    FULLY_PAID,
    NOT_PAID,
    PAD_TYPES,
    PADP,
    PADR,
    PARTIALLY_PAID,
    PAYR,
    SETTLED,
    Invoice,
    InvoiceReference,
    SettlementRow,
    invoice_view,
)

_DURATION = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?$")

# ---- shared helpers -------------------------------------------------------------------------------------------


def parse_within(value: str | None) -> timedelta | None:
    """ISO 8601 duration as the topics' `within` uses it (days, hours, minutes)."""
    if not value:
        return None
    m = _DURATION.match(value)
    if not m:
        raise ValueError(f"unsupported duration {value!r}")
    days, hours, minutes = (int(x) if x else 0 for x in m.groups())
    return timedelta(days=days, hours=hours, minutes=minutes)


def unsettled(pairs: list[tuple[Invoice, InvoiceReference]]) -> list[Invoice]:
    return [inv for inv, _ in pairs if inv.status not in SETTLED]


def is_return(row: SettlementRow) -> bool:
    if row.record_type in (PADR, PAYR):
        return row.status != FULLY_PAID
    return row.record_type in PAD_TYPES and row.status == NOT_PAID


# ---- cfs-paid-means-paydb-paid ----------------------------------------------------------------------------------


def _cfs_paid_candidates(ctx: RunContext) -> list[str]:
    fully_paid = [
        row.target_number
        for key in ctx.new_input.get("files", [])
        for row in ctx.source.rows(key)
        if row.target_type == "INV" and row.status == FULLY_PAID
    ]
    return [n for n in fully_paid if unsettled(ctx.source.invoices_on(n))] + list(
        ctx.source.credit_card_guard_candidates()
    )


def _cfs_paid_inspect(ctx: RunContext, number: str) -> dict[str, Any] | None:
    invoices = ctx.source.invoices_on(number)
    cfs = ctx.source.cfs_invoice(number)  # raises SourceUnavailable when CFS can't be read
    history = [
        {"row": r, "file_processed": ctx.source.settlement_file(r.file).processed}
        for r in ctx.source.history(number)
        if r.target_type == "INV" and r.status == FULLY_PAID
    ]
    if cfs is None or cfs.amount_due != 0 or not unsettled(invoices):
        return None
    # The wait counts from the first Fully PAID row: a repeated or later row doesn't restart it.
    paid_on = min((h["row"].application_date for h in history if h["row"].application_date), default=None)
    within = parse_within(ctx.check.get("within"))
    if paid_on and within and ctx.as_of.date() - paid_on < within:
        return None
    return {"invoices_on_number": [invoice_view(i, r) for i, r in invoices], "cfs_invoice": cfs,
            "fully_paid_history": history}


# ---- no-nsf-on-refunded-invoice ---------------------------------------------------------------------------------


def _refunded_nsf_candidates(ctx: RunContext) -> list[str]:
    numbers = [
        row.target_number
        for key in ctx.new_input.get("files", [])
        for row in ctx.source.rows(key)
        if row.target_type == "INV"
    ]
    return list(dict.fromkeys(numbers))


def _refunded_nsf_inspect(ctx: RunContext, number: str) -> dict[str, Any] | None:
    nsf = ctx.source.nsf_records(number)
    pad = [(inv, ref) for inv, ref in ctx.source.invoices_on(number) if inv.payment_method == "PAD"]
    if not nsf or not pad or not all(inv.refund for inv, _ in pad):  # any refund, partial included
        return None
    rows = [row for row in ctx.source.history(number) if row.target_type == "INV"]
    returned = min((r.application_date for r in rows if is_return(r) and r.application_date), default=None)
    credits = ctx.source.applied_credits(number)
    # A credit memo is unused at the return if no CMAP row applied it before the return's date.
    first_applied = {memo: min((r.application_date for r in rows if r.record_type == CMAP and r.source_txn == memo
                                and r.application_date), default=None)
                     for memo in dict.fromkeys(c.credit_memo for c in credits)}
    if returned and any(d and d < returned for d in first_applied.values()):
        return None
    return {
        "invoices_on_number": [invoice_view(i, r) for i, r in ctx.source.invoices_on(number)],
        "nsf_records": nsf,
        "return_date": returned.isoformat() if returned else None,
        "credit_memos_first_applied": {m: d.isoformat() if d else None for m, d in first_applied.items()},
        "applied_credits": credits,
        "settlement_rows": rows,
    }


# ---- no-flip-flop ------------------------------------------------------------------------------------------------


def _flip(row: SettlementRow) -> str | None:
    """R for a returned debit, P for a PAD debit that paid; None for rows that aren't part of the PAD cycle."""
    if row.target_type != "INV":
        return None
    if is_return(row):
        return "R"
    if row.record_type == PADP and row.status in (FULLY_PAID, PARTIALLY_PAID):
        return "P"
    return None


def _flip_flop_candidates(ctx: RunContext) -> list[str]:
    numbers = [
        row.target_number
        for key in ctx.new_input.get("files", [])
        for row in ctx.source.rows(key)
        if _flip(row)
    ]
    return list(dict.fromkeys(numbers))


def _flip_flop_inspect(ctx: RunContext, number: str) -> dict[str, Any] | None:
    lookback = parse_within(ctx.check.get("lookback"))
    since = ctx.as_of.date() - lookback if lookback else None
    cycle = [
        (row, _flip(row))
        for row in ctx.source.history(number)
        if _flip(row) and (since is None or row.application_date is None or row.application_date >= since)
    ]
    flips = [flip for _, flip in cycle]
    returns = flips.count("R")
    pad_after_return = "R" in flips and "P" in flips[flips.index("R"):]
    if returns <= 1 and not pad_after_return:
        return None
    return {
        "pattern": " ".join(flips),
        "returns": returns,
        "pad_payment_after_return": pad_after_return,
        "cycle_rows": [
            {"row": row, "file_processed": ctx.source.settlement_file(row.file).processed} for row, _ in cycle
        ],
    }


DETECTORS: dict[str, Detector] = {
    d.check_id: d
    for d in (
        Detector("cfs-paid-means-paydb-paid", _cfs_paid_candidates, _cfs_paid_inspect),
        Detector("no-nsf-on-refunded-invoice", _refunded_nsf_candidates, _refunded_nsf_inspect),
        Detector("no-flip-flop", _flip_flop_candidates, _flip_flop_inspect, auto_resolve=False),
    )
}
