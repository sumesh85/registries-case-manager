# sbc-pay code issues found while writing the payments knowledge

Status: To fix in sbc-pay · Found 2026-11-04 · Code at `upstream/main` `60b78a4b`

These are defects in sbc-pay, not behaviour the agent should reason about, so they are kept out of the
knowledge topics. Each is read from the code; none has been seen in an ops ticket yet. File paths and
lines are at the commit above; re-check against current `main` before fixing.

| # | Where | What happens | Effect | Suggested fix |
|---|---|---|---|---|
| 1 | `pay-queue/src/pay_queue/services/cgi_reconciliations.py:436, 438` (`_update_partner_disbursement`) | Logs with `current_app.logging.error(...)`. Flask has no `logging` attribute, so this raises `AttributeError` | Feedback that marks a reversal disbursement as completed, or a non-reversal as reversed, crashes feedback processing. The file was already marked received (`_is_processed_or_processing` commits `feedback_file_ref` first), so its remaining updates are lost and a re-delivery is skipped (`cgi-feedback-settles-items`) | Use `current_app.logger.error`; add a test for both mismatch branches |
| 2 | `pay-queue/src/pay_queue/services/eft/eft_reconciliation.py:234, 251` (`_apply_eft_pending_payments`) | Line 234 reads `shortname_link.id` on a dict (links are unstructured to dicts), raising `AttributeError`. Line 251 passes `ex=exception` to `eft_error_handling`, which has no `ex` parameter, raising `TypeError` inside the `except` | A short name whose link has a pending payment, or any error while applying credit, stops automatic application for every short name after it in the file. The file is already COMPLETED, so nothing retries (`eft-credit-applied`) | Use `shortname_link.get("id")`; accept and log the exception in `eft_error_handling` (or drop the argument); continue to the next short name |
| 3 | `jobs/payment-jobs/tasks/eft_task.py:362, 370` (`_create_receipt_and_invoice`), commit at `:170` | Creates and applies the CFS receipt before writing pay-db rows and committing | If anything after the CFS calls fails, pay-db rolls back but CFS keeps the receipt. The next night the job tries to create the same receipt number again, which CFS is likely to reject, so the link can stay PENDING (`eft-pending-payment-completes`) | Check CFS for an existing receipt `EFTCIL<id>` before creating it, and continue from there; or write pay-db first and reconcile |
| 4 | `jobs/payment-jobs/tasks/express_checkout_pad_notify_task.py:68-69` with `pay-api/src/pay_api/services/gcp_queue_publisher.py:28` | `publish_to_queue` returns silently when the topic is `None`; the job then stamps `partner_notified_at` | An express checkout partner with no topic configured is marked notified although nothing was sent (`held-event-sent` can't see it) | Make the job skip and log when there's no topic, without stamping; or have `publish_to_queue` report that nothing was sent |
| 5 | `pay-api/src/pay_api/services/payment_service.py:483` (`accept_delete`) | Sets `invoice.payment_status_code = DELETE_ACCEPTED` on the `Invoice` service object. It has no such field, so the invoice's `invoice_status_code` never becomes DELETE_ACCEPTED | Deletion relies only on the background thread started next. If that thread fails, the stale payment job's `_delete_marked_payments` (which looks for DELETE_ACCEPTED) never finds the invoice, so nothing retries | Set `invoice.invoice_status_code`; add a test that a failed thread leaves the invoice for the job |

Related, already tracked: a credit card payment of a CFS invoice whose payment row has the wrong payment
method fails the transaction although CFS shows it paid (bcgov/entity#33271, bug bcgov/entity#33287).

## Proposed improvement: an outbox for skips, errors and failed publishes

Not a defect, a suggestion for after the POC (the POC changes nothing in sbc-pay and reads pay-queue logs).

**Today** the conditions that matter most are only log lines: rows skipped with a warning, file errors,
and failed publishes of payment events, emails and lock/unlock events. Detecting them means parsing log
text, which breaks when a message is reworded, and the failed publishes are never retried.

**Proposal**
1. **Outbox table in pay-db.** pay-queue and payment-jobs write an event row in the same transaction as
   the change or the skip: event type, reason code, record type, CFS invoice number, invoice ID, file name,
   time. Typed fields only, no free text, no personal information.
2. **Relay.** A small job publishes outbox rows to Pub/Sub and marks them sent. It also retries the
   payment events, customer emails and lock/unlock events that failed, instead of only logging them.
3. **Reason codes.** One code per skip and error condition (e.g. credit card guard, invoice not found,
   CFS account not active, credit memo not in pay-db), stable across releases.

**Why an outbox and not a direct publish:** several of these problems are publish failures. Publishing
"the publish failed" to the same Pub/Sub that just failed loses it; a row written in the same
transaction doesn't.

**What it changes here:** detectors read the outbox (read-only) or subscribe to it, and cause matching
keys on reason codes instead of log templates (`no-silent-drop`, `failed-event-resent`). The invariant checks (e.g. `cfs-paid-means-paydb-paid`, `credit-matches-cfs`,
`no-flip-flop`, `cgi-file-gets-feedback`) stay: they catch outcomes nobody instrumented. Logs stay for history and replays.
