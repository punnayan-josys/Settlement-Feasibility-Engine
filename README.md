# Settlement Feasibility Engine

This repository contains a deterministic cashflow engine for evaluating whether
a debt settlement offer can be paid from a client's escrow account without the
account ever going negative.

The engine takes three inputs:

- a client escrow account and ledger,
- a creditor settlement offer,
- creditor-specific payment rules.

It returns either:

- a feasible creditor-payment and fee-collection schedule, or
- the minimum additional funding needed to make the offer feasible.

The implementation is intentionally small, explicit, and auditable. It uses
standard-library Python rather than an external optimization solver, while still
modeling the problem as hard constraints plus an objective.

## Domain Summary

A client deposits a fixed monthly draft into a single escrow account. From that
same account, the system must:

- pay the creditor settlement amount,
- collect the program fee,
- pay bank fees on creditor-payment dates,
- respect any fixed ledger debits that already exist,
- keep the running escrow balance non-negative at every date.

The creditor rules define how the creditor can be paid. Rules include payment
count limits, minimum payments, token-pay limits, tiered floors, even-payment
requirements, balloon permissions, bank fees, and program-fee percentage.

## Public Entry Point

The main API is:

```python
from feasibility.engine import evaluate_offer

result = evaluate_offer(client, offer, rules)
```

The returned `Result` serializes to:

```json
{
  "feasible": true,
  "pay_shape_used": "staircase",
  "schedule": [
    {
      "date": "2026-01-31",
      "creditor_payment_cents": 2500,
      "program_fee_cents": 7000,
      "bank_fee_cents": 500,
      "balance_cents": 0
    }
  ],
  "additional_funds": null
}
```

When no feasible schedule exists, `schedule` is `null` and
`additional_funds` contains both a lump-sum option and a monthly-increment
option.

## Project Layout

```text
.
|-- ASSIGNMENT.md
|-- feasibility/
|   |-- models.py      # input models, loaders, validation, date helpers
|   `-- engine.py      # payment planning, simulation, scoring, funding search
|-- cases/             # sample input cases
|-- tests/             # smoke tests, case tests, and edge-case coverage
|-- run.py             # CLI runner
`-- requirements.txt
```

## Setup

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

## Running

Evaluate one case:

```bash
python run.py cases/case1_feasible_even
```

Run with debug logs:

```bash
python run.py --verbose cases/case1_feasible_even
```

Run tests:

```bash
pytest -q
```

## Architecture

The engine is organized around five responsibilities.

### 1. Input Modeling

`feasibility.models` owns the domain models, JSON loading, date helpers, and
basic input validation.

Important choices:

- Money is represented as integer cents.
- Dates are `datetime.date`.
- The offer balance is modeled as `creditor_balance_cents`, matching the domain
  terminology.
- A `current_balance_cents` alias remains available for backward compatibility
  with older fixture drafts.
- Loaders validate obvious malformed data early, such as invalid draft days,
  negative fees, invalid settlement percentages, and malformed ledger entries.

### 2. Candidate Payment Planning

`feasibility.engine` generates candidate creditor-payment plans from the creditor
rules. It does not assume one fixed schedule shape. The shape follows from the
rules:

- `even` when `even_pays` is enabled,
- `balloon` when ballooning is allowed,
- `staircase` otherwise.

Each candidate plan is checked against structural payment constraints before it
is simulated.

### 3. Rule Validation

Generated plans must satisfy the hard creditor constraints:

- payment dates are consecutive cadence dates,
- payment dates do not go past the horizon,
- creditor payments sum exactly to the settlement total,
- payments are non-decreasing,
- each payment respects base minimums, token-pay limits, and tier floors,
- staircase schedules respect `max_segments`,
- bank fees apply only on creditor-payment dates.

The generator is not trusted as the final authority. Every candidate is validated
and then tested through the cashflow simulator.

### 4. Cashflow Simulation

The simulator is the source of truth for affordability.

For every relevant date it applies:

```text
starting balance
+ same-day credits
- fixed ledger debits
- creditor payment
- bank fee
- program fee
= ending balance
```

Credits are always applied before debits on the same date. A schedule is feasible
only when the running balance never drops below zero.

### 5. Funding Search

When no candidate schedule is feasible, the engine computes two independent
rescue options:

- the minimum lump-sum credit,
- the minimum uniform increment added to every future draft.

Both use the same feasibility solver and binary search. This keeps the definition
of "feasible" consistent across normal scheduling and minimum-funding analysis.

## Scheduling Objective

The objective is to collect the program fee as early as possible while still
obeying all creditor and cashflow constraints.

The engine uses reserve-aware fee front-loading:

1. Mandatory debits for the current date are paid first.
2. The simulator computes how much cash must be reserved for future mandatory
   debits.
3. Any remaining safe cash can be used to collect program fee.

This avoids a common greedy failure mode where the system collects too much fee
early and later cannot pay the creditor.

## Payment Shape Semantics

### Even

When `even_pays` is enabled, creditor payments are as equal as possible. If the
settlement total does not divide evenly by the payment count, remainder cents are
placed on the latest payments so the sequence remains non-decreasing.

Example:

```text
10001 cents over 2 payments -> [5000, 5001]
```

### Balloon

When ballooning is allowed, early payments are placed at their applicable floors
and the final payment absorbs the remaining settlement balance.

Token-pay limits and tier floors still apply to every payment position.

### Staircase

When neither even payments nor ballooning are enabled, the engine models the
schedule as contiguous segments. Each segment has one payment level, levels are
non-decreasing, and the number of distinct levels is capped by `max_segments`.

The staircase solver chooses the smallest valid early levels for a segment
layout, which leaves more cash available for early program-fee collection.

## Accuracy Strategy

Accuracy is handled in layers.

### Money

All money is stored as integer cents. Percentage-derived totals use explicit
round-half-up arithmetic through `Decimal`, avoiding Python's default banker's
rounding behavior.

### Dates

Payment cadence uses the shared monthly date helpers:

- true end-of-month cadence when the first payment date is end-of-month,
- day-of-month preservation for mid-month cadence,
- clamping when a month has fewer days.

### Rule Enforcement

Payment candidates are checked for exact sums, floors, token-pay exhaustion,
tier transitions, non-decreasing order, segment limits, and horizon boundaries.

### Cashflow

The simulator processes the ledger chronologically and applies credits before
debits on each date. The resulting balance on each schedule row is the balance
after all scheduled activity for that date.

### Fee Timing

Program fee is never collected before the first creditor payment date. Fee-only
cadence dates are allowed and do not incur bank fees.

### Additional Funding

The minimum lump sum and monthly increment are both computed with the same
solver. Because adding more funds cannot make a feasible schedule infeasible,
binary search is safe and efficient.

## Design Decisions and Impact

| Decision | Reason | Impact |
|---|---|---|
| Deterministic search instead of OR-Tools/Pyomo/PuLP | The input size is small and the rules are domain-specific. | Easier review, debugging, and explainability. |
| One simulator as the source of truth | Candidate generation alone is not enough proof. | Prevents schedules that overdraft escrow. |
| Reserve-aware fee collection | Naive greedy fee collection can starve future payments. | Preserves early-fee objective without breaking creditor payments. |
| Round-half-up with `Decimal` | Financial rounding must match the rule exactly. | Prevents cent-level mismatches. |
| Binary search for funding | Feasibility is monotonic with added funds. | Efficient minimum-funding calculation. |
| Load-time validation | Bad inputs should fail early and clearly. | Better operator and developer feedback. |
| Backward-compatible offer alias | Older fixtures used `current_balance_cents`. | New spec inputs and old fixtures both work. |

## Stakeholders

The design impacts several groups:

- **Clients**: schedules are rejected if they would make escrow go negative.
- **Creditors**: payment totals, floors, tiers, and cadence constraints are
  enforced.
- **Business operations**: program fees are collected as early as safely possible.
- **Support teams**: output rows are auditable by date, amount, fee, and balance.
- **Engineers**: payment planning, validation, simulation, and funding search are
  separated for maintainability.
- **Reviewers and auditors**: decisions are deterministic and reproducible.

## Tradeoffs

### Why not a full optimization solver?

A full solver would be more scalable for large planning horizons or many segment
levels. It would also add dependency weight and make the business reasoning less
direct. For this input size, deterministic search is simpler and more auditable.

### Why not pure greedy scheduling?

Pure greedy scheduling is fast but fragile. It can fail around exact sums,
future debits, fee timing, token-pay limits, and tier floors. The implemented
approach still uses greedy fee collection, but only after calculating future
cash reserves.

### Why enumerate staircase segments?

The current `max_terms` and `max_payments` inputs are small. Enumerating
segment layouts keeps the implementation readable. For hundreds of payments, the
staircase planner should be replaced with an integer optimization model while
retaining the same simulator and validator.

## Assumptions

- Existing ledger entries on or before `as_of_date` are already reflected in the
  client's current escrow balance.
- Future ledger credits represent the draft schedule.
- Future ledger debits are fixed commitments and cannot be moved or modified.
- The lump-sum rescue credit is placed on `as_of_date`, because earlier funds are
  weakly more useful than later funds.
- Monthly increment applies uniformly to every future draft after `as_of_date`.
- Fee-only cadence dates are allowed through the horizon and do not incur bank
  fees.
- Balloon schedules still respect all position-level floors, token rules, and
  tiers.

## Guardrails

When a schedule is infeasible, the engine reports whether each funding option is
inside the configured guardrail:

- monthly increment must be no more than
  `max(10000, round_half_up(0.40 * draft_amount_cents))`,
- lump sum must be no more than `round_half_up(0.65 * offer_total)`.

The engine still reports the computed minimum even when it violates the
guardrail, along with `within_guardrail = false`.

## Tests

The test suite covers:

- all provided sample cases,
- exact settlement and fee totals,
- non-negative running balances,
- even-payment remainders,
- token-pay exhaustion,
- tier boundaries and overlapping tiers,
- `max_segments` rejection,
- horizon-date inclusion,
- fixed ledger debits,
- same-day credit-before-debit ordering,
- zero-balance schedules,
- reserve-aware fee collection,
- lump-sum and monthly-increment guardrail rejection,
- loader validation,
- round-half-up behavior.

Current verification:

```bash
pytest -q
# 22 passed
```

## Operational Notes

Use `--verbose` to see candidate-plan counts during evaluation:

```bash
python run.py --verbose cases/case2_infeasible_minima
```

The debug output is intentionally lightweight. In a production service, this
would typically become structured logs with request IDs, creditor identifiers,
case IDs, and persisted decision traces.

## Known Limitations

- Staircase enumeration is tuned for small payment counts.
- Input validation catches malformed local case data, but it is not a full API
  schema layer.
- The lump-sum funding date is fixed at `as_of_date`; real payment rails might
  impose later availability dates.
- The engine returns one best schedule according to the implemented objective,
  not every valid schedule.
