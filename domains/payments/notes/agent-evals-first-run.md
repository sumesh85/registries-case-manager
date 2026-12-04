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
- **Missing replays:** the no-anomaly case (bcgov/entity#34952) and a second known cause have no curated
  fixture.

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
