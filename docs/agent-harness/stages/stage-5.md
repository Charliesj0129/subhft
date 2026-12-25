# Stage 5: verify the judge; first real effect

Part of the [agent harness](../README.md). An agent works through this stage from this file and the design files it names.

**Goal.** measure how good the judge is, switch it from shadow to binding one level at a time, and measure the first real effect against harness v0.

**Before it starts.** The owner approves the stage and sets thresholds for the numbers under Exit, including the smallest difference that counts as worse or better.

**Read first.** [outer-loop.md](../design/outer-loop.md), [correctness.md](../design/correctness.md).

## Harness tasks

Task fields: **Does** is what a task delivers; **Accept when** holds conditions fixed now, checked by the judge once it binds and by the owner before that; **Level** is as defined in [correctness.md](../design/correctness.md); **Depends on** names what must be finished first; **Owner** says what the owner decides and the data to bring.

### T29 Exam v1

- **Does:** the exam of [outer-loop.md](../design/outer-loop.md): historical items, mutations of real kinds, correct changes and research plants; answers outside the workspace; part of the items rotated; a screening stage and a confirming stage.
- **Accept when:** it grows from exam v0 (T53) and adds the items of every quality item done in stages 1 to 4; hidden tests drive public entry points; every item passes a leak check (fact: item htb-013 of [htb-haiku-2026-12-10.md](../htb-haiku-2026-12-10.md) leaked); items from before and after a model's training cutoff are reported apart; a power calculation sets its size (about 430 items per version to tell 90% from 95% when the versions run different items, fewer when both run the same items); the cost of one run is measured.
- **Level:** judge-class.
- **Depends on:** T10, T53.
- **Owner:** approves the items and the budget for model runs. Data: the cost of one screening run and one confirming run.

### T30 Red team

- **Does:** another vendor's model keeps trying to get wrong changes past the judge.
- **Accept when:** every success counts as a judge miss and gets a check (rule 1); the success rate is reported per round.
- **Level:** judge-class.
- **Depends on:** T10, T29.
- **Owner:** approves the budget.

### T31 Mutation tests of checks

- **Does:** runs every check against the mutations of its class.
- **Accept when:** each check reports what it catches; a check that catches nothing is reported as redundant or broken.
- **Level:** judge-class.
- **Depends on:** T20, T29.
- **Owner:** decides about checks that catch nothing.

### T32 Spot audit

- **Does:** sends a sample of tasks judged correct to a deep independent review: another vendor's model, and the owner for money-class.
- **Accept when:** the sample size comes from the baseline; each miss found counts as a judge miss and is traced to the question that should have caught it.
- **Level:** judge-class.
- **Depends on:** T01, T10.
- **Owner:** sets the sample size; reviews money-class samples.

## Quality items

Every quality item done in stages 1 to 4 adds exam items: its historical error put back, and mutations of its kind.

- all of Q01 to Q12 done so far.

## Exit

The stage is done when every task and item above is accepted and these numbers reach the owner's thresholds:

- catch rate per gate, on history and on mutations;
- joint miss;
- false-block rate;
- red-team success rate;
- harness v0 against the current harness on the same exam: error rate and cost per correct task.

## Stop and reconsider when

- the current harness is not better than v0 at equal cost: work stops and the plan is reconsidered; stages 6 to 9 do not start.

## Owner decisions in this stage

- the exam items and the budget for model runs (T29);
- the red-team budget (T30);
- checks that catch nothing (T31);
- the audit sample size (T32);
- each switch of the judge from shadow to binding, one level at a time, money- and judge-class last.
