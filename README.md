# registries-case-manager

Finds anomalies across BC Registries systems, opens a case for each one, investigates it with an agent,
and proposes fixes for staff to approve. Detection and execution are deterministic; the model only
investigates, diagnoses, proposes and explains. Proven, low-risk fixes can later run automatically under
policy.

The core is domain-agnostic. Each system plugs in as a **domain pack** (data sources, detectors, tools,
actions, knowledge topics). Payments (sbc-pay) is the first domain.

**Status:** design done; building toward a narrow demo (`cfs-paid-means-paydb-paid`, `no-nsf-on-refunded-invoice` and `no-flip-flop`). Run the
tests with `uv run pytest`.

- Design: [docs/design.md](docs/design.md)
- Domain pack contract: [docs/domain-pack.md](docs/domain-pack.md)
- Domains:
  - [payments](domains/payments/README.md) (`PAY`): sbc-pay, CFS/CAS, settlement files

## Layout

```
core/skills/         domain-neutral agent skills (e.g. investigate-case)
src/core/        domain-neutral library (knowledge bundle, detector runtime)
src/payments/    payments pack code (sources, detectors)
tests/               tests (uv run pytest)
docs/                core design, domain-pack contract, research
domains/<domain>/    one pack per system: README, knowledge/ (skills), actions, evals/, ...
openspec/            OpenSpec: specs/core/<capability>, specs/<domain>/<capability>, changes/
```
