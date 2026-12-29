# Engineering correctness

Part of the [agent harness design](../README.md), which explains the marks (Fact, Earlier analysis, Talk, Inference, Proposal).

**Definition.** A delivered task is correct when no reproducible counter-example is found afterwards. Until then it is unverified, provisionally correct or correct, depending on how far its evidence reaches. All evidence is produced by the judge itself.

**Counting**

- Acceptance conditions are judged; tasks are counted. Cards come from the owner or the judge program, and agents cannot split them. One wrong acceptance condition makes the whole task wrong; otherwise splitting one hard condition into many easy ones would dilute the rate.
- Money-class tasks must also keep the standing conditions, for example: positions equal the sum of fills; an order's admission slot is returned when the order ends; one symbol-metadata instance in the whole system; no new orders after a risk halt; positions and PnL match the reference version on both comparison layers ([reference.md](reference.md)).
- A program computes the level from the files changed: money, data, operations or other, the highest one applying. Shared code imported by money modules is money-class.
- **Judge-class:** changing or removing a check, test, reference version, exam item or guard. At least as strict as money-class, because it changes what counts as correct; it must also show that it still catches the known errors.

**Five questions**

| Question | Evidence | Who decides |
|---|---|---|
| 1. Is it what was asked? | acceptance conditions written and frozen before work; a later change needs approval again | money- and judge-class: the owner; other levels: another model checks against the task text, the owner can veto |
| 2. Did what should change, change? | the judge runs before and after: fails before, passes after | program |
| 3. Did what should not change, stay? | tests and replay compared before and after, listing the components and paths covered; some replay days unknown to the agent | program |
| 4. Were sibling places missed? | the program lists every sibling place, and each needs a conclusion | the program lists; another vendor's model hunts for misses and can only veto |
| 5. Does it hold in real operation? | the program lists the situations the changed files must meet (roll, settlement, night session, reconnect, restart recovery, price limits); each must really happen; money-class must also match the broker statement | judge program and statement |

- Question 1 is answered before work, 2 to 4 before merge, 5 after going live.
- Anything not covered is unverified. A condition about PnL, for example, cannot pass on `make replay`, whose fills "say nothing about profit" (`scripts/replay_orders.py:10`).
- Evidence depends on the kind of task: a refactor needs identical replay; a performance change needs before and after on the same machine with unchanged output; a new feature needs acceptance tests written first and failing first.
- Fact: a candidate bug-fix skill already asks for a table of every caller, writer and exit (`docs/agent-harness/candidate-skills/fix-bug/SKILL.md`); it is not active.

**Four states**

- **Wrong:** a reproducible counter-example exists. Red is first sorted into product, test, environment and main-already-red; only product red makes a task wrong.
- **Unverified:** any of questions 1 to 4 lacks evidence.
- **Provisionally correct:** questions 1 to 4 have evidence, but the situations of question 5 have not all happened.
- **Correct:** all five have evidence. A later counter-example turns it to wrong.

**Merging**

- Money- and judge-class tasks merge only with evidence for questions 1 to 4.
- When the reference version disagrees with the broker statement, every money-class task released since the last match returns to unverified.
- Transition: until the reference version and full replay exist, question 3 is often unverified for money-class work. Merging then needs the owner's release of each task, registered as an exception.
- The judge's verdicts bind only after it is verified: it starts in shadow mode and binds level by level from [stage 5](../stages/stage-5.md) on. Money- and judge-class verdicts bind last and still need the owner.

**Error accounting**

- An error is charged to the change that introduced it, however late it is found. Example: the private symbol-metadata copy behind the 2026-12-22 multiplier error has been in `PositionStore` since at least 2025-12-15; it showed when trading moved to a contract missing from the symbol file (`src/hft_platform/execution/positions.py:194`).
- Only implementation errors count as engineering errors: an approved acceptance or standing condition broken. Requirement errors (built as written, the condition was wrong) are counted separately; earlier analysis: the 4 wrong self-declared completions all came from two vaguely written tasks, which is why question 1 asks before work starts. Requirement changes (the owner changed their mind) are not errors.
- Failures before merge are part of the loop and count only as cost.
- A standing condition already broken before the change is recorded separately, not charged to the change.

**Measuring**

| Metric | How | Guards against |
|---|---|---|
| error rate | per level and merge-month cohort (the changes merged in one calendar month): wrong ÷ delivered, with the shares of unverified, provisionally correct and correct beside it | "correct ÷ (correct + wrong)" hides unverified work, and slow promotion skews it |
| catch rate | historical errors put back into today's code, plus generated mutations, per gate; part of the items kept outside the workspace | real incidents are too rare: showing an error rate below 0.25% takes about 1,200 tasks without a failure |
| joint miss | the same exam items | gates that all miss the same kind |
| false-block rate | correct changes submitted on purpose | blocking everything |
| sibling misses | question-4 misses found later | the largest known source of errors |
| completion | assigned tasks finished | picking only easy tasks |
| hunting continues | the nightly replay, fuzzing and statement comparison did not stop | "no errors" because nobody looked |

- Generated mutations cover the kinds that really happened: a private copy replacing shared data, a default for missing data, a shifted day boundary, FIFO swapped with average cost. Arithmetic mutations alone would overstate the catch rate. Fact: the position-kernel cross-check draws the multiplier itself and gives it to both sides (`tests/unit/test_roadmap_unit04_position_kernel.py:40`), so it catches arithmetic errors but not a wrong multiplier.
- Model cost uses the same unit: cost per correct task.

**Still open:** the level table, the required-situations table and the standing-conditions list are judge-class and need the owner's approval (T02 in [stage 1](../stages/stage-1.md), T03 and T04 in [stage 3](../stages/stage-3.md)). Money-class grows because shared code counts, and the owner also approves acceptance conditions and transition releases, so the owner's time may become the bottleneck; not estimated. The incident exam runs 10 items today.

## Sibling places (proposal)

Not yet agreed with the owner. Question 4 needs a program that lists every sibling place; earlier analysis found that 25 to 26 of 43 past cases (33 of them fixes) missed one. The list would be the union of:

- the pattern the fix removed, searched for across the repository;
- callers of the changed function and of every helper the change touches;
- every writer and reader of the state involved, test fakes included;
- every implementation of the same interface or protocol;
- the components that the flow map shows sharing the same resource.

Another vendor's model then hunts for places outside the list and can only veto. A sibling found later that the list missed is a judge miss and adds a rule to the method (rule 1). Fact: the candidate bug-fix skill already asks for callers, writers and exits, by hand (`docs/agent-harness/candidate-skills/fix-bug/SKILL.md:14`).
