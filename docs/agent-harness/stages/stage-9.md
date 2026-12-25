# Stage 9: engineering swarm

Part of the [agent harness](../README.md). An agent works through this stage from this file and the design files it names.

**Goal.** tasks on different components run in parallel without raising the error rate.

**Before it starts.** The owner approves the stage and sets thresholds for the numbers under Exit, including the smallest difference that counts as worse or better.

**Read first.** [research.md](../design/research.md), [correctness.md](../design/correctness.md).

## Harness tasks

Task fields: **Does** is what a task delivers; **Accept when** holds conditions fixed now, checked by the judge once it binds and by the owner before that; **Level** is as defined in [correctness.md](../design/correctness.md); **Depends on** names what must be finished first; **Owner** says what the owner decides and the data to bring.

### T50 One writer per component and a merge queue

- **Does:** lets tasks on different components run in parallel, one writer per component at a time, merging one at a time through the judge.
- **Accept when:** a second writer on a locked component is refused; merges pass the judge in order; money- and judge-class tasks run one at a time until the reference version and replay can locate errors to components.
- **Level:** judge-class.
- **Depends on:** T10, T26.
- **Owner:** decides when parallel work opens.

## Quality items

Quality items on different components are the first parallel work.

- quality items on different components, one writer per component.

## Exit

The stage is done when every task and item above is accepted and these numbers reach the owner's thresholds:

- error rate per level with parallel work, against one writer at a time;
- merges pass the judge in order.

## Stop and reconsider when

- the error rate rises: back to one writer at a time.

## Owner decisions in this stage

- when parallel work opens.
