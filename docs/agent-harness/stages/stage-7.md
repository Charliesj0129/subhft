# Stage 7: outer loop and routing

Part of the [agent harness](../README.md). An agent works through this stage from this file and the design files it names.

**Goal.** the harness improves itself one measured change at a time, and work moves to cheaper models only where error rates allow.

**Before it starts.** The owner approves the stage and sets thresholds for the numbers under Exit, including the smallest difference that counts as worse or better.

**Read first.** [outer-loop.md](../design/outer-loop.md), [kernel.md](../design/kernel.md).

## Harness tasks

Task fields: **Does** is what a task delivers; **Accept when** holds conditions fixed now, checked by the judge once it binds and by the owner before that; **Level** is as defined in [correctness.md](../design/correctness.md); **Depends on** names what must be finished first; **Owner** says what the owner decides and the data to bring.

### T37 Round runner

- **Does:** runs one round as in [outer-loop.md](../design/outer-loop.md): the program picks the target from the ledger, an agent proposes one change, the exam compares old and new, the trade-off rule and the counter-metric decide, and the result goes to the ledger.
- **Accept when:** one change per round; the loop has its own budget and its cost is counted; three rounds without gain pause it for the owner; nothing judge-class is adopted without the owner.
- **Level:** judge-class, because it changes what agents are given.
- **Depends on:** T05, T29.
- **Owner:** approves its budget.

### T38 Model change procedure

- **Does:** on a new model, reruns the exam, measures routing again and slims the harness by removing parts group by group.
- **Accept when:** a part goes when removing it changes nothing on the exam; the exam's line between old and new items moves to the new training cutoff.
- **Level:** other.
- **Depends on:** T29, T39.
- **Owner:** approves removing judge-class parts.

### T39 Routing by measured error rate

- **Does:** decides which model does which task type from error rates measured on the exam and in the ledger.
- **Accept when:** a cheaper model takes a task type only when its measured error rate is not worse; the ledger records the model of every task.
- **Level:** other.
- **Depends on:** T05, T29.
- **Owner:** sees each change.

## Quality items

Quality task types are the first to be routed.

- quality task types move to cheaper models only where their measured error rate is not worse.

## Exit

The stage is done when every task and item above is accepted and these numbers reach the owner's thresholds:

- cost per correct task against harness v0, with the error rate not worse.

## Stop and reconsider when

- three rounds in a row without improvement pause the loop for the owner.

## Owner decisions in this stage

- the loop's budget (T37);
- removing judge-class parts (T38);
- each routing change (T39).
