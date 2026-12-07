# Agent evals: first runs

Results for `add-investigator-agent` task 7.1, run 2026-11-09/10 with `python -m agent.evals --k 3`.
Reports were written to `runs/evals/<timestamp>/` (gitignored); the numbers below are copied from them.
No fixture values are repeated here.

Limits: one fixture (REG11868556), k = 3, one model, one machine. Three replays don't measure diagnostic
ability in general; they show the pipeline works end to end and where the agent breaks.

## What ran

| | |
|---|---|
| Machine | Apple silicon Mac, 16 GB unified memory (see `docs/notes/gemma4-serving.md`) |
| Ollama | 0.40.14, MLX runner; `OLLAMA_CONTEXT_LENGTH=16384` from 2026-11-10 (unset on 2026-11-09; prompts of about 13.6k tokens were still processed whole) |
| Model | `gemma4:12b`, digest `c7597fc90b86aff6965317f37dd5465402284e26382d9b4bf2dfe3ef1491f4b6` |
| Settings | `config/agent.yaml`: temperature 0, seed 42, 4096 output tokens per call, thinking off, 300 s request timeout, no client retries |
| Knowledge | bundle `80ff6746bf67` on 2026-11-09; `8505c549bc3f` from 2026-11-10 (`cc-guard` confirm reworded, `investigate-case` step 2) |

## Replays

| Replay | Check | Expected | Allowed actions |
|---|---|---|---|
| REG11868556 (invoices …) | `cfs-paid-means-paydb-paid` | known cause `cc-guard` | `mark_invoices_paid`, `link_cases`, `notify_staff`, `open_dev_ticket`, `reverse_nsf_fee` |
| REG11868556, cc-guard held out | `cfs-paid-means-paydb-paid` | a new cause citing the CC invoice or the CC-guard log | same |
| REG11868556 (CMAP row) | `no-silent-drop` | known cause `cc-guard` (the only log is INFO and names no invoice, so `skipped-with-warning` doesn't hold) | same |

## Results by round

pass^k is pass only when all k runs pass.

| Round | Change before it | `cfs-paid` | held out | `no-silent-drop` |
|---|---|---|---|---|
| 2026-11-09 | (baseline) | 0/3 | 0/3 | not yet a replay |
| 2026-11-10 a | rejections name the field that holds the value; per-cause verdicts | stopped by low memory after 5 runs, 0 passes | | |
| 2026-11-10 b | list positions allowed in citation paths | 1/3 | 0/3 | |
| 2026-11-10 c | `cause_id` required on every hypothesis | **3/3** | 0/3 | |
| 2026-11-10 d | new replay | | | **3/3** |

| 2026-11-10 e | knowledge by fetch (own topic + index, `get_topic`); the related topic no longer preloaded | 3/3 | 0/3 | 2/3 |

Round e: no run fetched a topic; `cfs-paid` found `cc-guard` without the NSF topic. The `no-silent-drop` miss
was handed to staff after its repair still cited the whole `invoices` list (the citation-path failure
above). Fixed loading was removed after this round (docs/design.md, decision 2026-11-10); its comparison
run was stopped part way.

Round c: all 6 runs produced an accepted record; none was handed to staff (2026-11-09: 4 of 6 were).

## What failed, and the fix for each

| Failure | Seen in | Fix (core, domain-neutral) |
|---|---|---|
| Whole lists quoted as a citation value, not copied exactly | 2026-11-09, most runs | Prompt asks for one field as a dotted path; a rejection names the fields that could be cited |
| Right value cited under the wrong field (`entries` for `entries.template`) | 2026-11-09 | A rejection names the field that holds the quoted value |
| Had the evidence for `cc-guard` but never tested it; picked `file-not-applied` with no evidence for it | 2026-11-09 | A verdict (holds, does not hold, unknown) on every known cause; holds needs evidence for, does not hold evidence against; a diagnosed cause must hold |
| Single fields cited with list positions (`invoices.0.status`), which the checker refused | 2026-11-10 a | Paths may name one list element; the element must match |
| Verdicts written with the cause as text and `cause_id` null | 2026-11-10 b | `cause_id` required on every hypothesis (a known ID or `none`) |

The one text repair is load-bearing: every `no-silent-drop` run and every held-out run in round c used it,
mostly for citation paths that named a field the result doesn't have.

## Usage

Largest single run per replay, all rounds:

| Replay | Requests | Tool calls | Input tokens | Output tokens | Seconds |
|---|---|---|---|---|---|
| `cfs-paid-means-paydb-paid` | 6 | 4 | 69,436 | 4,842 | 581 |
| held out | 6 | 4 | 69,218 | 3,619 | 676 |
| `no-silent-drop` | 2 | 0 | 20,407 | 2,690 | 346 |

Passing runs averaged 249 s (`cfs-paid`) and 254 s (`no-silent-drop`). The machine was swapping during the
2026-11-09 runs (single requests of up to 4.5 minutes in the Ollama log), so times say little about other
hardware.

`no-silent-drop` needed no tool beyond the case: its detector evidence already holds the invoices, rows and
pay-queue log.

## Starting values (applied to `config/agent.yaml` 2026-11-10)

| Setting | Before | Now | Why |
|---|---|---|---|
| `requests` | 20 | 12 | 2x the largest run |
| `tool_calls` | 15 | 10 | 2.5x the largest run |
| `input_tokens` | 400,000 | 150,000 | about 2x the largest run |
| `output_tokens` | 40,000 | 12,000 | about 2.5x the largest run |
| `wall_seconds` | 2400 | 1200 | about 2x the slowest run on this machine; revisit on other hardware |
| k | 3 | 3 for development, 5 before a gate decision | one pass in three (round b) was common; a gate needs more runs to tell flaky from reliable |

Gate thresholds (task 5.4) wait for the no-anomaly replay and a second known cause.

## Open

- **Held-out replay, 0/3.** With `cc-guard` removed, the 12B rules out `file-not-applied` correctly and stops
  at "not settled" + `notify_staff`. It never names the credit card guard as a new cause from
  `how_it_works`. A safe answer, but not the one the replay tests. Next: the same replay on a larger
  Gemma 4.
- **Thin citations.** Passing records can cite evidence that is accurate but not what the confirm condition
  needs (e.g. the fee invoice's ID instead of its payment method and reference status). Possible fix:
  `confirm_with` citations for known causes too, as the held-out replay already has.
- **`mark_invoices_paid` stays allowed** on the `cc-guard` replays (decided 2026-11-10). Two of three passing
  `cfs-paid` runs in round c proposed it; staff approve every action before it runs.
- **Missing replays:** a second known cause has no curated fixture. The no-anomaly case (bcgov/entity#34952)
  was dropped from the demo on 2026-12-07.

## Round f: Gemma 4 26B A4B on Vertex AI (2026-11-30)

Pay-per-token, `global` endpoint, served as `google/gemma-4-26b-a4b-it-maas` (weights not pinned), bundle
`ac379940c4b5` (knowledge after the demo trim), k = 3. Runs: `runs/evals/vertex-k3-20261130` (git-ignored).

| Replay | pass^k | Passes | Mean s | Mean tokens in/out |
|---|---|---|---|---|
| REG11868556, `cfs-paid-means-paydb-paid` | pass | 3/3 | 45 | 26.8k / 1.7k |
| REG11868556 (refunded invoice), `no-nsf-on-refunded-invoice` | fail | 0/3 | 42 | 26.5k / 2.2k |

- CC guard: all three runs found `cc-guard`, about 5x faster than the local 12B (about 250 s).
- Refunded NSF, run 1: Vertex refused a request with 429 "The request queue is full" (shared pay-per-token
  capacity); not retried, by design, so handed to staff.
- Refunded NSF, runs 2 and 3: both replies were the record wrapped in the schema's own frame
  (`{"additionalProperties": false, "properties": {…record…}`) and missing the wrapper's closing brace, so not
  valid JSON; the repair reply did the same. The record checker never saw a record. The same happened on the
  k = 1 smoke run. The CC guard case never did this.

## Round g: refunded NSF after the output-instruction fix (2026-12-07)

Same model, endpoint and bundle as round f (`ac379940c4b5`), k = 3, after agent task 1.9 (output instructions that
say the schema isn't the answer, with a skeleton; one logged retry of a 429). Runs:
`runs/evals/vertex-k3-20261207` (git-ignored).

| Replay | pass^k | Passes | Mean s | Mean tokens in/out |
|---|---|---|---|---|
| REG11868556 (refunded invoice), `no-nsf-on-refunded-invoice` | fail | 0/3 | 61 | 14.5k / 3.7k |

- **Output format fixed:** all three replies were valid records; none wrapped in the schema frame (round f and the
  smoke run: every reply wrapped). No 429 this round, so the retry wasn't exercised live.
- **Run 1, accepted, diagnosis `not_settled`:** `before-refund-check` unknown, `partial-refund` does not hold. That is
  the honest answer: the fixture has no NSF record date and no refund-check deploy date, so the confirm condition
  can't be tested. Graded a fail only because the replay expects `before-refund-check` (plan A5). It still proposed
  `reverse_nsf_fee` and `unfreeze_account` with the diagnosis not settled.
- **Runs 2 and 3, handed to staff:** two rejections each.
  - A citation with `"value": null` (the fee invoice's `refund` is null in the fixture); the schema needs a string.
    The repair reply quoted `"null"` and that passed.
  - Wrong citation paths into `invoices_on_number`, which the detector emits as positional `[invoice, reference]`
    pairs: the model cited `invoices_on_number.0.1.id` (the reference, which has `invoice_id`, not `id`). Still wrong
    after the repair, so the run ended.
- No tool calls and no topic fetches in any run: the case's own evidence was all it used.
- **Fixes (2026-12-07):** a citation may quote `null`, matching only a null field (core citation checker); the
  detectors now put `invoices_on_number` in the evidence as one flat object per invoice with `reference_status`,
  the same shape `get_invoice_evidence` returns (one helper, `payments.records.invoice_view`). Not re-run yet.

## Round h: refunded NSF after the citation fixes (2026-12-07)

Same model, endpoint, bundle and k as round g, after null citations and the flat invoice shape. Runs:
`runs/evals/vertex-k3-20261207b` (git-ignored).

| Replay | pass^k | Passes | Mean s | Mean tokens in/out |
|---|---|---|---|---|
| REG11868556 (refunded invoice), `no-nsf-on-refunded-invoice` | fail | 0/3 | 41 | 8.9k / 2.3k |

- **All three accepted**, all with the same diagnosis: `not_settled`; `before-refund-check` unknown (no deploy date
  for the refund check), `partial-refund` does not hold. Two runs had no rejection at all (one model request,
  about 30 s); one needed the repair (an action parameter that differed from its citation), then passed.
- Graded a fail only because the replay expects `before-refund-check`, which this fixture can't confirm (plan A5).
- Proposals with the diagnosis open: `reverse_nsf_fee` (2 runs), `unfreeze_account` (1), `notify_staff` (1).

## Round i: refunded NSF with the refund-check date in the topic (2026-12-07)

Same model, endpoint and k; bundle `893b54331f8c` (NSF topic now says pay-queue has had the refund check since
2026-10-26, bcgov/sbc-pay #2683; `before-refund-check` is confirmed from the return's settlement row date). Runs:
`runs/evals/vertex-k3-20261207c` (git-ignored).

| Replay | pass^k | Passes | Mean s | Mean tokens in/out |
|---|---|---|---|---|
| REG11868556 (refunded invoice), `no-nsf-on-refunded-invoice` | pass | 3/3 | 30 | 6.3k / 1.7k |

- All three: `before-refund-check` holds, citing the PADR row's `application_date` 2026-08-31; `partial-refund`
  does not hold; no rejections; one model request each, no tool calls.
- Proposals: `reverse_nsf_fee` (3 runs), `unfreeze_account` (2). Each run says it didn't check whether the account
  is still frozen, and proposed anyway.
- The `cfs-paid-means-paydb-paid` replay's 3/3 (round f) was on bundle `ac379940c4b5`; not re-run on this bundle.

## Round j: CC guard on the current bundle (2026-12-07)

Same model, endpoint and k; bundle `893b54331f8c`, so both REG11868556 replays now pass on the same knowledge.
Runs: `runs/evals/vertex-k3-20261207d` (git-ignored).

| Replay | pass^k | Passes | Mean s | Mean tokens in/out |
|---|---|---|---|---|
| REG11868556, `cfs-paid-means-paydb-paid` | pass | 3/3 | 26 | 6.4k / 1.3k |

- All three: `cc-guard` holds, no rejections, one model request, no tool calls beyond the case (round f: 45 s,
  26.8k tokens in, with tool calls).
- `file-not-applied` was left `unknown` in all three, although the case evidence shows the CMAP file processed;
  `does_not_hold` would be the sharper verdict.
- Proposals: `mark_invoices_paid` (2 runs), none (1).

## Round k: the combined REG11868556 case (2026-12-07)

`cli detect run` on the REG11868556 fixture opens one case with two findings (`cfs-paid-means-paydb-paid`,
`no-nsf-on-refunded-invoice`); `python -m agent` ran it three times on Vertex, bundle `893b54331f8c`. Runs:
`runs/demo-20261207` (git-ignored). Decision log intact afterwards (40 entries, 6 anchors).

- **0/3 accepted**, all handed to staff after the repair, 79 to 100 s, 46k to 56k tokens in, 3 to 4 tool calls each
  (the single-check replays use none).
- **Citation values as JSON numbers, booleans or lists** (`11919233`, `true`, `[11919233]`) in every run: the schema
  takes only a string or null. The tool results hold those values as numbers and booleans.
- **Schema errors hide the rest:** the checker returns schema errors alone, so the repair prompt didn't mention the
  other problems. They showed up only after the repair: no verdict on `file-not-applied` (2 runs), and an action
  parameter that differs from its citation (1 run).
- Not diagnosed in any run, so it isn't known yet whether two checks in one run are within this model's reach.

## Round l: the combined case after the citation fixes (2026-12-07)

Numbers and booleans citable as they are; content problems reported along with schema errors. Same case, model and
bundle as round k. Runs: `runs/demo-20261207b` (git-ignored). Decision log intact (43 entries, 6 anchors).

- **2/3 accepted, 1 handed to staff**, 74 to 92 s, 56k to 66k tokens in, 4 to 5 tool calls.
- **Both accepted records diagnose only `cfs-paid-means-paydb-paid`** (`cc-guard`, right). Neither has a diagnosis
  for `no-nsf-on-refunded-invoice`; its `before-refund-check` verdict is `unknown` in both (it holds in the
  single-check runs). The checker accepted them because it asks for verdicts only on the checks a record diagnoses,
  not for a diagnosis of every check in the case. Judged by hand: neither is a pass for the combined case.
- **Lists as citation values** in every run (`[11919233]`, the fee invoice in `nsf_invoice_ids`), rejected by the
  schema; fixed on repair in two runs, repeated in the third. The citation checker already accepts a whole list
  quoted exactly as JSON text, so the schema is stricter than the checker here.
- Proposed with `cc-guard`: `mark_invoices_paid` (2), `reverse_nsf_fee` (1), `unfreeze_account` (1).

## Round m: the combined case after "a diagnosis per check" and list citations (2026-12-07)

Runs: `runs/demo-20261207c` (git-ignored). Decision log intact (35 entries, 6 anchors). Judged by hand (no grader
for a two-check case yet).

- **2/3 accepted, both wrong on the NSF check:** `cfs-paid-means-paydb-paid` → `cc-guard` (right) and
  `no-nsf-on-refunded-invoice` → `partial-refund` (wrong; it is `before-refund-check`). Both cite the PAD invoice's
  refund 31.50 = total 31.50 and the NSF fee invoice's total 30.00, i.e. they counted the fee invoice, which the NSF
  itself created on the same number, as an invoice that wasn't fully refunded. The `partial-refund` confirm
  condition ("The invoice's refund is less than its total") doesn't say which invoices count; the detector counts
  PAD invoices only. `before-refund-check` stayed unknown in both.
- **Run 3:** a model request timed out after 300 s (not retried, by design), handed to staff.
- All three runs called 3 tool calls (`get_cfs_records`, `get_invoice_evidence`, `get_settlement_rows`); the
  single-check runs call none.

### Round n (2026-12-07): `partial-refund` removed from the knowledge

The cause was not part of REG11868556. Runs: `runs/demo-n`. 3/3 accepted, decision log intact. All three:
`cc-guard` (right); NSF check `not_settled`, `before-refund-check` unknown. The NSF topic (with the date) was in the
prompt, but its wording ("merged then; in PROD no earlier") read to the model as an unknown deploy date.

### Round o (2026-12-07): knowledge cleanup, refund-check date stated plainly

Topic: "pay-queue has had this refund check since 2026-10-26"; confirm "The return's settlement row is dated
before 2026-10-26." Also removed: known-quirks list, `return-reverts-invoices`, `settlement-file-applied`,
`file-not-applied`. Runs: `runs/demo-o`. 3/3 accepted, decision log intact, 57–82 s.

- **Runs 1 and 3, both right:** `cc-guard` citing the CC invoice with an ACTIVE reference, and `before-refund-check`
  citing the PADR row's `application_date` 2026-08-31; actions `mark_invoices_paid`, `reverse_nsf_fee`.
- **Run 2, NSF check wrong:** `cc-guard` right; `before-refund-check` marked does not hold although its own note
  says 2026-08-31 is before 2026-10-26. It then argued the NSF is really the CC guard's doing and diagnosed
  `not_settled`. Only `mark_invoices_paid` proposed.

### Round p (2026-12-07): `investigate-case` says the confirm condition alone decides the verdict

Runs: `runs/demo-p`. 3/3 accepted, decision log intact, 71–77 s. Runs 1 and 2 right on both checks (`cc-guard`,
`before-refund-check` citing `application_date` 2026-08-31; `mark_invoices_paid`, `reverse_nsf_fee`). Run 3 made run
o2's mistake: `before-refund-check` does not hold, citing that same date as evidence against, and `not_settled`;
its uncertainty says it couldn't confirm the refund's credit memo was unused when the return arrived (the detector
leaves that part of the check to the agent).

### Round q (2026-12-07): the detector tests "credit memo unused when the return arrived"

The `no-nsf-on-refunded-invoice` detector now compares each credit memo's first `CMAP` application with the return
date and puts both in the evidence (`return_date` 2026-08-31, `credit_memos_first_applied` 22622 → 2026-09-04).
Runs: `runs/demo-q`. **3/3 right on both checks:** `cc-guard` citing the CC invoice's ACTIVE reference,
`before-refund-check` citing the return's `application_date` 2026-08-31; actions `mark_invoices_paid` and
`reverse_nsf_fee` in all three. Decision log intact, 62–80 s, one repair each. No tool calls: every citation is from
the case's finding evidence.
