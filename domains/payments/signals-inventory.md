# Signals inventory: warnings, errors and support emails

Status: Draft · Updated 2026-10-29 · Code at `main` `5426b330`

Where sbc-pay's pay-api, pay-queue and payment-jobs log warnings or errors, or email the support team. Tests excluded.
These are inputs for payments-domain detectors (check `no-silent-drop` and the warning baselines).

## Emails to the support team

All go to `IT_OPS_EMAIL` through the Notify API, by one of two mechanisms:
- pay-queue `send_error_email` (`pay-queue/src/pay_queue/services/email_service.py:42`)
- payment-jobs `JobFailureNotification` (`pay-api/src/pay_api/services/email_service.py:234`)

| Where | Subject | When it sends | Switch |
|---|---|---|---|
| `pay-queue/src/pay_queue/services/payment_reconciliations.py:300` | Payment Reconciliation Failure | Any CSV row error in a CAS settlement file: unknown record type, no invoice found, wrong target type, 0 or more than 1 reference, unexpected CMAP status, failure creating payments or credits | `DISABLE_CSV_ERROR_EMAIL`, default off |
| `pay-queue/src/pay_queue/services/cgi_reconciliations.py:95` | CGI feedback | EJV or AP feedback with ERRORED status; failed refunds or disbursements | `DISABLE_EJV_ERROR_EMAIL`, default off |
| `pay-queue/src/pay_queue/services/eft/eft_reconciliation.py:59` | EFT TDI17 Reconciliation Failure | EFT file errors when a table name is passed | Always on |
| `jobs/payment-jobs/invoke_jobs.py:182` | Invoke Job Failure - {job} | Any job that crashes | Always on |
| `jobs/payment-jobs/tasks/cfs_create_invoice_task.py:136, 221, 357, 369, 506, 519, 577` | CFS Create Invoice Job Failure | Errors creating PAD, EFT, OB or routing slip invoices, or cancelling routing slip invoices; PAD or EFT invoice already exists | Always on |
| `jobs/payment-jobs/tasks/routing_slip_task.py:127, 201, 268` | Routing Slip Linking / Correction / Void Job Failure | Errors per routing slip | Always on |
| `jobs/payment-jobs/tasks/routing_slip_task.py:586` | Routing Slip Adjustment Job Failure | Adjustment errors | `DISABLE_RS_ADJUSTMENT_ERROR_EMAIL`, default off |
| `jobs/payment-jobs/tasks/ap_task.py:134` | AP Task Job Failure | AP file errors | `DISABLE_AP_ERROR_EMAIL`, default off |
| `jobs/payment-jobs/tasks/ejv_partner_distribution_task.py:86` | EJV Partner Distribution Job Failure | GL or distribution mismatch | `DISABLE_EJV_ERROR_EMAIL`, default off |

Every `DISABLE_*_EMAIL` defaults to `"true"` (disabled) in `pay-queue/src/pay_queue/config.py:126-128` and
`jobs/payment-jobs/config.py:178-181`; only the test configs set them to `False`. TODO: confirm the values
deployed in TEST and PROD (env vault). If they aren't overridden, settlement-file and CGI errors email nobody.

Bug: `jobs/payment-jobs/invoke_jobs.py:190` hardcodes `file_name="ejv_partner_distribution"` for every job
failure email.

Other emails, not to support: refund approvals to Keycloak role holders (`refund.py`, `eft_refund.py`,
`product_auth_util.py`), statement notifications, and customer mail through mailer events.

## Silent skips and logged-only problems

### pay-queue: `pay-queue/src/pay_queue/services/payment_reconciliations.py`

| Line | Level | Message | Why it matters |
|---|---|---|---|
| 654 | **info** | Cannot mark CC invoices as PAID. | CC guard: a settled payment is silently dropped (check `cfs-paid-means-paydb-paid`) |
| 747 | **info** | Ignoring duplicate NSF message | Could hide a genuine second return |
| 771 | warning | Ignoring NSF message… all its invoices were refunded | Refund skip working as intended (check `no-nsf-on-refunded-invoice`); worth counting |
| 165 | warning | Payment not found for receipt number… skipping creation | Settlement row with no effect in pay-db |
| 217 | warning | Payment account not found for invoice number… skipping creation | Same |
| 442 | warning | Invoice not found for… skipping creation | Same |
| 428 | warning | Invoice not COMPLETED, but consolidated version COMPLETED (paid by credit card) | Consolidated invoice edge case |
| 558 | warning | Applied Credit exists with application_id… | Credit application seen twice |
| 562 | warning | Credit with cfs_identifier… not found | Credit sync gap (check `credit-matches-cfs`) |
| 888, 899 | warning | Error fetching credit memo / receipt | Credit sync skipped for that credit |
| 1046 | error | Customer Account received as X, but expected Y | Settlement row for the wrong account |
| 1077-1078 | error + warning | Notification to Queue failed for the Payment Event | Partner never told; no retry |
| 1126-1127 | error + warning | Notification to Queue failed for the Account Mailer | Customer never told; no retry |

### pay-queue: other files

| Where | Level | Message |
|---|---|---|
| `cgi_reconciliations.py:436, 438` | error | Marking as completed when it was a reversal / reversed when it was not |
| `cgi_reconciliations.py:453, 460` | warning | Invoice disbursement status or date overridden |
| `cgi_reconciliations.py:559, 579, 611` | error | Refund, EFT refund or non-government disbursement failed |
| `eft/eft_reconciliation.py:267, 284` | error | EFT file with invalid header or trailer |
| `resources/worker.py:60` | warning | Invalid queue message type |

### pay-api: `pay-api/src/pay_api/...`

| Where | Level | Message |
|---|---|---|
| `services/payment_transaction.py:519` | **critical** | ALERT: Paid Amount is less than owed amount |
| `services/payment_transaction.py:510` | warning | CAS shows settled… Treating the payment as complete |
| `services/payment_transaction.py:540` | warning | Invoice already has a COMPLETED reference, skipping duplicate processing |
| `services/payment_transaction.py:544` | warning | No invoice reference found, creating one |
| `services/payment_transaction.py:315` | warning | No active invoice reference for invoice |
| `services/payment_transaction.py:641` | exception | Notification to Queue failed, marking the transaction as EVENT_FAILED |
| `models/invoice_reference.py:84` | warning | Multiple COMPLETED invoice references, using most recent |
| `services/direct_sale_service.py:311` | warning | Transaction approved but hash mismatch |
| `services/direct_sale_service.py:409` | error | Refund already detected |
| `services/direct_sale_service.py:429` | error | Matching distribution code to revenue account not found |
| `services/payment_service.py:570` | error | PayBC unavailable while verifying invoice before delete (check `paid-invoice-not-deleted` guard firing) |
| `utils/auth_event.py:58-59, 86-87` | error + warning | Lock or unlock event publish failed: auth and pay can disagree on frozen state |
| `services/base_payment_system.py:238` | error | Notification to Queue failed for the Payment Event |
| `services/payment_account.py:696, 788` | error | Account mailer or unlock publish failed |
| `services/payment_account.py:751` | error | Error reversing invoice number |
| `services/base_payment_system.py:201` | warning | Account is frozen, rejecting invoice creation |
| `services/online_banking_service.py:76` | warning | CAS online banking account create failed, left PENDING for retry |
| `services/partner_disbursements.py:63, 67` | error | Partner disbursement not found / duplicate reversal |
| `services/cfs_service.py:572` | warning | No distribution code found for line item |
| `services/bcol_service.py:68, 172` | error | BCOL service fee anomalies |
| `services/eft_service.py:287` | error | EFT invoice payment could not be reversed |
| `services/auth.py:228` | warning | No contacts found for account |

### payment-jobs: `jobs/payment-jobs/...`

| Where | Level | Message |
|---|---|---|
| `tasks/adhoc/invoice_status_check.py:170-225` | warning + error | Refund, amount or status mismatch between pay-db and PayBC. Already an invariant checker; reuse it as a detector |
| `tasks/stale_payment_task.py:102` | warn | Error on delete_payment |
| `tasks/stale_payment_task.py:137, 159, 165` | error | Errors verifying invoices with PayBC |
| `tasks/direct_sale_automated_refund_task.py:83, 138, 169, 179` | error | Credit card refund errors, RJCT or DECLINED |
| `tasks/bcol_refund_confirmation_task.py:111` | error | Refund total mismatch between pay-db and COLIN |
| `tasks/routing_slip_task.py:356` | warning | Routing slip skipped: pending invoices |
| `tasks/routing_slip_task.py:386` | error | Adjustment skipped |
| `tasks/routing_slip_task.py:449, 464, 488` | error | Rollback failed for routing slip |
| `tasks/eft_task.py:172, 202, 231, 237, 248` | error | EFT credit link and reversal problems |
| `tasks/eft_statement_due_task.py:326` | error | No recipients, statement notification skipped |
| `tasks/ap_task.py:332, 339` | warning | Disbursement config missing, corp type skipped |
| `tasks/cfs_create_account_task.py:90, 185, 193` | error | CFS account creation failed or needs user input |
| `tasks/ejv_partner_distribution_task.py:159, 218` | error | Stat fee GST GL not pointing to distribution code GL |
| `utils/mailer.py:88, 123, 164` | error + warning | Mailer publish failed |

## Totals

| Service | warning | error | exception | critical |
|---|---|---|---|---|
| pay-api | 16 | 45 | 5 | 2 |
| pay-queue | 14 | 15 | 0 | 0 |
| payment-jobs | 8 (incl. 2 `warn`) | 52 | 3 | 0 |

## What this means for the case manager

- Emails are per file or per job, HTML to an inbox: no deduplication, no link to the affected invoice or
  account, no record of who acted. They are a first input for the case store.
- Info-level skips (CC guard, duplicate NSF) and failed queue publishes (mailer, payment event, auth
  lock/unlock) aren't emailed at all. Each leaves another system out of sync. These should be detectors
  first.
- `invoice_status_check` already compares pay-db with PayBC and can be wrapped as a detector.
- Independent of the agent: raise `payment_reconciliations.py:654` and `:747` to warning, and confirm the
  `DISABLE_*_EMAIL` values in each environment.
