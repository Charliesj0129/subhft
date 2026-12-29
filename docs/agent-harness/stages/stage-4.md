# Stage 4: reference version and statement

Part of the [agent harness](../README.md). An agent works through this stage from this file and the design files it names.

**Goal.** an independent reference checks positions and PnL after every fill, and the broker statement calibrates the reference every day.

**Before it starts.** The owner approves the stage and sets thresholds for the numbers under Exit, including the smallest difference that counts as worse or better.

**Read first.** [reference.md](../design/reference.md).

## Harness tasks

Task fields: **Does** is what a task delivers; **Accept when** holds conditions fixed now, checked by the judge once it binds and by the owner before that; **Level** is as defined in [correctness.md](../design/correctness.md); **Depends on** names what must be finished first; **Owner** says what the owner decides and the data to bring.

### T26 Reference version of positions and PnL

- **Does:** the independent reference of [reference.md](../design/reference.md): FIFO, night-session trades counted to the next trading day, account plus contract, its own calendar and contract specifications, missing data an error, settlement price at day end, two comparison layers.
- **Accept when:** another vendor's model that has not seen the platform code writes it; it is small enough to be read whole; the 2026-12-22 error put back is caught and the correct version raises nothing; platform components are swapped in one at a time and then together; on recorded days the method-independent layer matches the platform, or every difference is explained without adapting the reference to the platform.
- **Level:** judge-class.
- **Depends on:** T09.
- **Owner:** approves the worked examples; names the independent sources of contract specifications, the trading calendar and settlement prices; confirms the Friday-night rule and the settlement price on a statement.

### T27 Statement calibration outside the workspace

- **Does:** a program outside every agent workspace compares the reference with the broker statement each day.
- **Accept when:** account data never enters a workspace, a log, memory or the repository, shown by a secret scan; agents see only match or mismatch and its type; a mismatch returns money-class verdicts since the last match to unverified (T10). It does not reuse `scripts/daily_reconcile.py` ([Q04](../quality/Q04.md)).
- **Level:** judge-class; it handles account data.
- **Depends on:** T10, T26.
- **Owner:** decides where it runs, how the daily statement reaches it, and who can read its output.

### T28 Nightly fuzzing against the reference

- **Does:** compares money code with the reference every night on randomly generated fills.
- **Accept when:** the point value comes from the symbol data instead of being drawn and handed to both sides (fact: `tests/unit/test_roadmap_unit04_position_kernel.py:40` does that, so it cannot catch a wrong point value); a point value of 1 for an unknown symbol, and FIFO swapped with average cost, are both caught; failures go to the ledger.
- **Level:** judge-class.
- **Depends on:** T26.
- **Owner:** approves.

## Quality items

Each item becomes a task card and goes through this stage's harness; its result is part of the evidence that the harness works.

- [Q02](../quality/Q02.md) average cost, renamed.
- [Q04](../quality/Q04.md) reconciliation of cost and PnL.

## Exit

The stage is done when every task and item above is accepted and these numbers reach the owner's thresholds:

- the method-independent layer matches the platform on recorded days, or each difference is explained;
- the 2026-12-22 error, put back, is caught by the reference;
- statement calibration runs every day outside every workspace;
- nightly fuzzing runs.

## Stop and reconsider when

- a mismatch between reference and statement cannot be explained: money-class verdicts since the last match return to unverified, and no money-class work merges until it is explained.

## Owner decisions in this stage

- the worked examples of the reference (T26);
- the Friday-night rule and the settlement price, confirmed on a statement;
- where the calibration runs and who can read its output (T27).
