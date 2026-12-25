# Stage 3: money-class work through the judge

Part of the [agent harness](../README.md). An agent works through this stage from this file and the design files it names.

**Goal.** money-class tasks get evidence for questions 1 to 4, and the first interface changes in the trading code go through that path.

**Before it starts.** The owner approves the stage and sets thresholds for the numbers under Exit, including the smallest difference that counts as worse or better.

**Read first.** [correctness.md](../design/correctness.md), [determinism.md](../design/determinism.md), [reference.md](../design/reference.md).

## Harness tasks

Task fields: **Does** is what a task delivers; **Accept when** holds conditions fixed now, checked by the judge once it binds and by the owner before that; **Level** is as defined in [correctness.md](../design/correctness.md); **Depends on** names what must be finished first; **Owner** says what the owner decides and the data to bring.

### T03 Required-situations table

- **Does:** maps changed files to the situations that must really happen before question 5 can be answered: contract roll, settlement, night session, reconnect, restart recovery, price limits.
- **Accept when:** each situation has a signature a program detects in recordings or logs; for each, a past occurrence is found or the gap is listed.
- **Level:** judge-class.
- **Depends on:** T02.
- **Owner:** approves the table. Data: past occurrences per situation. Fact: the roll code was fixed nine times between 2026-04 and 2026-11 (`tests/integration/test_contract_roll_drill.py:3`).

### T04 Standing conditions

- **Does:** turns the money-class standing conditions of [correctness.md](../design/correctness.md) into checks: positions equal the sum of fills; an order's admission slot is returned when it ends; one symbol-metadata instance; no new orders after a halt; both comparison layers match the reference version.
- **Accept when:** each condition is a runtime or replay check that names the historical error it exists for and catches that error when it is put back; a correct run raises nothing.
- **Level:** judge-class.
- **Depends on:** T02. The reference condition waits for T26 (stage 4).
- **Owner:** approves the list. Data: the historical error behind each condition.

### T21 Rules for the uncovered classes

- **Does:** gives each class that T20 finds uncovered its strongest workable control: a static rule or a runtime check until an interface change is approved.
- **Accept when:** each rule names its historical error, catches it when it is put back, and passes mutation tests (T31, stage 5); new violations are blocked first, with a baseline that only falls (`scripts/ratchet_baselines.toml`); exceptions go through T19.
- **Level:** judge-class.
- **Depends on:** T19, T20.
- **Owner:** approves each rule.

### T22 Data package: shared symbol metadata as a required argument

- **Does:** prepares the data for the first interface change in [determinism.md](../design/determinism.md): one symbol-metadata instance, built in the startup wiring and passed to every component ([Q07](../quality/Q07.md)).
- **Accept when:** the package gives how often the class occurred; every place that changes (fact: 10 construction sites in `src/`; earlier analysis: about 18 places in product code and about 718 constructor calls in tests); replay identical before and after (T09); the 2026-12-22 error turning into a type error or a failing test; the estimated cost. No trading code changes before the owner approves.
- **Level:** other, as a proposal; the change it proposes is money-class.
- **Depends on:** T01, T09.
- **Owner:** decides whether to change the interface.

### T23 Data package: one trading day and one clock

- **Does:** prepares the data for one definition of the trading day, the statement's, kept in one calendar module and read through an injected clock ([Q01](../quality/Q01.md)).
- **Accept when:** every place that computes a day or a session is listed with its definition; the worked example of Q01 is shown on recorded days; the change to the daily-loss stop is shown with replay before and after. No trading code changes before the owner approves.
- **Level:** other, as a proposal; the change it proposes is money-class.
- **Depends on:** T09.
- **Owner:** decides; confirms on a statement how a Friday night session is counted.

### T24 Generators

- **Does:** templates for code that is hard to write right: a new strategy, adapter or risk check. A template change regenerates every copy.
- **Accept when:** generated code passes every check; regenerating after a template change updates every copy; exam items that add such code do not get worse (T29, stage 5).
- **Level:** the level of the code generated.
- **Depends on:** T20.
- **Owner:** approves the first templates.

### T25 Order life cycle: state machine and TLA+

- **Does:** estimates the cost and benefit of modelling the order life cycle as a state machine with a single exit, checked with TLA+.
- **Accept when:** the estimate lists the states, the transitions, the past incidents in the life cycle, and what a model would have caught; nothing is built before the owner decides.
- **Level:** other, as an estimate.
- **Depends on:** T01.
- **Owner:** decides.

## Quality items

Each item becomes a task card and goes through this stage's harness; its result is part of the evidence that the harness works.

- [Q07](../quality/Q07.md) one symbol-metadata instance; starts after the owner approves the T22 data package.
- [Q03](../quality/Q03.md) an explicit "missing" instead of defaults.
- [Q01](../quality/Q01.md) one definition of the trading day; starts after the owner approves the T23 data package.
- [Q11](../quality/Q11.md) hot-path latency becomes a standing condition of question 3.

## Exit

The stage is done when every task and item above is accepted and these numbers reach the owner's thresholds:

- each standing condition catches its historical error when it is put back;
- money-class tasks carry evidence for questions 1, 2 and 4, and for question 3 from replay and the standing conditions; where question 3 needs the reference version, the verdict stays unverified until stage 4;
- approvals per day;
- violations per rule, which only fall.

## Stop and reconsider when

- approvals per day exceed the owner's threshold: the way of approving is redesigned before more money-class work;
- a standing condition cannot be checked: it stays unverified and the owner decides.

## Owner decisions in this stage

- the required-situations table (T03) and the standing conditions (T04);
- each new rule (T21);
- the two interface changes (T22, T23), and on a statement how a Friday night session is counted;
- the first templates (T24);
- TLA+ for the order life cycle (T25).
