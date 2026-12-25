# Goal, rules and the kernel

Part of the [agent harness design](../README.md), which explains the marks (Fact, Earlier analysis, Talk, Inference, Proposal).

## Goal, priorities and rules

- **Goal:** the cost per correct result and the failure rate both fall to 1% of today's, and the research side can run large agent swarms that look for strategies.
- **Today's two numbers are unknown;** [stage 0](../stages/stage-0.md) measures them (see Baseline in [outer-loop.md](outer-loop.md)).
- **Priority:** correctness, then model cost, then time.
- **Trade-off rule** for any change to the harness or to the way work is done:
  - correctness drops: roll back, however much it saves;
  - correctness rises: keep, even if it costs more;
  - no difference: compare model cost, then time.
- **Rule 1:** an error that got past the gates is fixed and also gets a gate, so that its class cannot pass again.
- **Rule 2:** only while correctness does not drop, a type of work moves to a cheaper model, or better to a program.
- **Not doing:** an own agent loop, PARL-style training, Lean proofs.

## One kernel, two factories

Engineering and research run the same kernel:

task card → start package → agent ⇄ check and replay → judge (a program, not a model) → ledger → new checks, tools and rejections

- **Attempts are free; claims are scored.** Engineering claims by submitting a task, research by sending an idea to the confirm zone.
- **Evidence comes only from the judge's own rerun.** Output or numbers pasted by an agent never count. Talk: an automated research system was caught fabricating logs.
- **Gates differ in kind:** tests, replay, the reference version, review by another vendor's model. How often all of them miss the same error is measured on the exam ([outer-loop.md](outer-loop.md)), not computed by multiplying single-gate rates, which would assume they miss independently.
- **Every metric has a counter-metric,** and a **permanent red team** tries to get wrong work past the judge.

## What counts as cost (proposal)

Not yet agreed with the owner; T51 settles it before T01 runs.

- **Counted:** model tokens of every attempt, failed ones included; the compute of checks, replay and the judge; the outer loop; rework of an error found later, charged to the change that introduced it.
- **Recorded beside it until the owner decides:** the owner's time, and losses from incidents.
- **Per correct task:** the denominator is tasks judged correct or provisionally correct, per merge-month cohort. A task later found wrong leaves the denominator; its cost stays.
- **Comparing versions:** on the fixed exam, with the same items and budget. Real tasks differ in size, so their cost per task confirms a result rather than deciding it.

## The owner's time

- The design asks the owner to approve a lot: acceptance conditions of money- and judge-class tasks, the level and situation tables, standing conditions, exceptions, changes to the judge, and each release during the transition. Money- and judge-class work never merges automatically.
- Fact: main had 77 first-parent commits in the 30 days to 2026-12-26 (from `git log`). If the import rule makes most of the code money-class, approvals grow with output.
- The ledger records the owner's minutes per task and approvals per day, and the owner sets a threshold for both before stages 1 and 3. When approvals exceed it, the way of approving is redesigned before more money-class work.
- Open: whether the owner's time counts as cost ([open-questions.md](open-questions.md)).

## Stages and stopping

- The work is split into [stages](../README.md#stages). Each builds one harness capability and uses it at once on product quality items, which are its first real tasks.
- Before a stage starts, the owner sets thresholds for its exit numbers. A stage is done when its harness tasks and quality items are accepted and the numbers reach the thresholds. When they do not, work stops and the plan is reconsidered.
- Stage 5 is the first point where the effect is measured: the current harness against harness v0 on the same exam. Without an improvement at equal cost, stages 6 to 9 do not start.
