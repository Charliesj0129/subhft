# Stage 6: memory

Part of the [agent harness](../README.md). An agent works through this stage from this file and the design files it names.

**Goal.** lessons that cannot become checks are kept, pushed by triggers, and earn their place on the exam.

**Before it starts.** The owner approves the stage and sets thresholds for the numbers under Exit, including the smallest difference that counts as worse or better.

**Read first.** [memory.md](../design/memory.md).

## Harness tasks

Task fields: **Does** is what a task delivers; **Accept when** holds conditions fixed now, checked by the judge once it binds and by the owner before that; **Level** is as defined in [correctness.md](../design/correctness.md); **Depends on** names what must be finished first; **Owner** says what the owner decides and the data to bring.

### T33 Lessons and system facts

- **Does:** lessons and system facts as in [memory.md](../design/memory.md): one fact per file, a generated index; each item with source, check, date, scope, dependencies and triggers; pushed by triggers.
- **Accept when:** a lesson is accepted only with the reason it cannot be a check; a system fact is a pointer plus a check that proves it; a change to a dependency marks an item stale and reruns its check; memory that loosens a check is refused without the owner; external content is quarantined; a secret scan runs on every write.
- **Level:** judge-class for memory that loosens a check, other otherwise.
- **Depends on:** T05.
- **Owner:** reviews the current agent memory and settings once; nobody has reviewed them for this design.

### T34 Daily consolidation

- **Does:** a program merges duplicates, marks stale items, reruns checks, archives unused items and proposes checks for recurring slips.
- **Accept when:** nothing is deleted, only archived; rejections never expire; memory that cannot be read is an error.
- **Level:** other.
- **Depends on:** T33.
- **Owner:** approves.

### T35 Compaction fields and the handover test

- **Does:** keeps the fixed fields word for word through compaction, and sometimes replaces an agent mid-task with a fresh one that gets only the work state.
- **Accept when:** after compaction the fixed fields are identical; the handover test reports repeated work and broken decisions.
- **Level:** other.
- **Depends on:** T07.
- **Owner:** approves.

### T36 Memory on the exam

- **Does:** runs the exam with and without memory.
- **Accept when:** memory is kept only if correctness does not drop and cost falls, or correctness rises.
- **Level:** other.
- **Depends on:** T29, T33.
- **Owner:** sees the result.

## Quality items

Lessons come from the quality work of stages 1 to 5; each is first tried as a check.

- lessons from Q01 to Q12.

## Exit

The stage is done when every task and item above is accepted and these numbers reach the owner's thresholds:

- recurrence of known kinds;
- checks added against notes added;
- push hit rate and memory error rate;
- handover results;
- memory on the exam (T36).

## Stop and reconsider when

- memory does not help on the exam: it is not kept.

## Owner decisions in this stage

- one review of the current agent memory and settings (T33).
