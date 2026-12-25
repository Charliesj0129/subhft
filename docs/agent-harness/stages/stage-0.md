# Stage 0: measure today

Part of the [agent harness](../README.md). An agent works through this stage from this file and the design files it names.

**Goal.** know today's numbers before anything changes. No task in this stage changes product code: T52 and T53 add records and exam items, and T53 spends the model budget the owner approves.

**Before it starts.** The owner approves the stage and sets thresholds for the numbers under Exit, including the smallest difference that counts as worse or better.

**Read first.** [kernel.md](../design/kernel.md), [outer-loop.md](../design/outer-loop.md).

## Harness tasks

Task fields: **Does** is what a task delivers; **Accept when** holds conditions fixed now, checked by the judge once it binds and by the owner before that; **Level** is as defined in [correctness.md](../design/correctness.md); **Depends on** names what must be finished first; **Owner** says what the owner decides and the data to bring.

### T01 Baseline

- **Does:** computes today's cost per correct task and error rate after merge, per level and merge-month cohort (the changes merged in one calendar month), with the definitions in [correctness.md](../design/correctness.md) and the cost definition of T51, and re-derives every earlier-analysis number in [open-questions.md](../design/open-questions.md).
- **Accept when:** a program computes each number read-only from git history (a fix that is fixed again is charged to the original change), CI records and agent run records; each number links to the commits and runs behind it; the owner spot-checks a sample; each earlier-analysis number is confirmed, corrected or removed from the design.
- **Level:** other (read-only).
- **Depends on:** the error rate after merge needs nothing and can start first; the cost per correct task waits for T51 and for the owner's choice of run records. Per-level numbers are recomputed once T02 is approved (stage 1).
- **Owner:** says when to start and which run records may be read. Raw records stay outside the repository; only totals enter it.
- **Status:** first measurement in [baseline.md](../baseline.md); open: the owner's spot check, numbers per level, and money.

### T51 Cost definition

- **Does:** fixes what the cost per correct task counts, starting from the proposal in [kernel.md](../design/kernel.md).
- **Accept when:** the owner approves the numerator, the denominator, and whether the owner's time and incident losses are added or recorded beside; T01 uses it.
- **Level:** judge-class, because it changes what counts.
- **Depends on:** nothing.
- **Owner:** decides.

### T52 Harness v0

- **Does:** records today's harness as version 0, so that every later version is compared with the same starting point: the commit, the agent instructions, hooks, settings and the models in use.
- **Accept when:** harness v0 can be restored in a clean worktree from the record alone; local settings that are private are recorded outside the repository.
- **Level:** other.
- **Depends on:** nothing.
- **Owner:** confirms which local settings belong to v0.

### T53 Exam v0

- **Does:** a first, small exam from material that exists: the ten tasks in `agent_bench/tasks/` and the ten replayable scenarios in `scripts/roadmap/incident_scenarios/`, run with harness v0.
- **Accept when:** every item has hidden tests that drive public entry points and passes a leak check; the score and cost of harness v0 are recorded; its limit is stated: twenty items cannot tell close versions apart.
- **Level:** judge-class.
- **Depends on:** T52.
- **Owner:** approves the budget for the v0 runs.

### T54 Incident classification

- **Does:** classifies the records of `docs/incidents/incident_inventory.yaml` by what triggered them (a merged change; time, such as a roll or a session boundary; an external system, such as the broker or the SDK; a deploy or an environment setting) and by the error classes in [determinism.md](../design/determinism.md).
- **Accept when:** every record has a class and the line it rests on; records that fit no class are listed; the owner spot-checks a sample. Fact: the inventory has 65 records: 54 production incidents, 4 deploy defects, 3 recurring conditions, 2 near misses and 2 audits; it serves the roadmap target of reconstructing every historical incident (`docs/incidents/incident_inventory.yaml:4`).
- **Level:** other (read-only).
- **Depends on:** nothing.
- **Owner:** spot-checks; uses the result to order the quality items.

### T20 Map existing gates to error classes

- **Does:** shows, for each error class in [determinism.md](../design/determinism.md), its strongest current control, and for each existing gate the classes it covers.
- **Accept when:** every class has a control or "none"; every gate has at least one class or is marked for review; it covers at least `.importlinter`, `scripts/check_float_in_financial_paths.py`, `scripts/check_discipline.py`, `scripts/check_ratchet_baselines.py`, `scripts/arch_conformance_gate.py` and `scripts/code_canary_gate.py`.
- **Level:** other (read-only).
- **Depends on:** nothing.
- **Owner:** reviews the gaps.

## Quality items

This stage changes no product code; its quality work is an inventory.

- [Q13](../quality/Q13.md) research data inventory: the inventory part.

## Exit

The stage is done when every task and item above is accepted and these numbers reach the owner's thresholds:

- today's error rate after merge per merge-month cohort, with the method and a spot-checked sample;
- today's cost per correct task, or the reason it cannot be computed yet;
- the score and cost of harness v0 on exam v0;
- the share of incidents per kind of trigger (T54);
- the map of existing gates to error classes, with its gaps (T20).

## Stop and reconsider when

- This stage changes no product code, so nothing has to stop. If the baseline cannot be computed from records, the owner decides whether exam v0 alone serves as the baseline.

## Owner decisions in this stage

- when T01 starts, and which agent run records it may read;
- the cost definition (T51);
- which local settings belong to harness v0 (T52);
- the budget for exam v0 runs (T53);
- a spot check of the samples of T01 and T54.
