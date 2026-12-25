# Stage 8: research swarm

Part of the [agent harness](../README.md). An agent works through this stage from this file and the design files it names.

**Goal.** a swarm explores widely without producing more false discoveries, under one confirm budget for all research.

**Before it starts.** The owner approves the stage and sets thresholds for the numbers under Exit, including the smallest difference that counts as worse or better.

**Read first.** [research.md](../design/research.md), [memory.md](../design/memory.md).

## Harness tasks

Task fields: **Does** is what a task delivers; **Accept when** holds conditions fixed now, checked by the judge once it binds and by the owner before that; **Level** is as defined in [correctness.md](../design/correctness.md); **Depends on** names what must be finished first; **Owner** says what the owner decides and the data to bring.

### T40 One confirm ledger for all research

- **Does:** one confirm budget for every research path: the bar-study judge, the candidate loop and the swarm.
- **Accept when:** a confirm read anywhere is charged to the one ledger before it runs; the threshold depends only on the confirm budget; a read without a ledger to record it is refused, not skipped (fact: today it goes unrecorded when the evidence root is missing, `src/hft_platform/alpha/evidence.py:535`).
- **Level:** judge-class.
- **Depends on:** T05.
- **Owner:** approves the budget of each sealed period.

### T41 Physical isolation of sealed data

- **Does:** runs the judge under another account or in a container whose data explorer processes cannot read; strategies run without network or file writes.
- **Accept when:** an explorer process that tries to read sealed data fails at the operating-system level (tested); a strategy that opens a socket or writes a file fails.
- **Level:** judge-class.
- **Depends on:** nothing.
- **Owner:** decides on an account or a container, and where it runs.

### T42 Exposure ledger

- **Does:** records, for each data period, which tools, agents, memory summaries and live runs have seen it, and the training cutoffs of the models used.
- **Accept when:** a period seen anywhere is used for exploration only; it builds on the existing held-out access ledger (`src/hft_platform/alpha/evidence.py:519`).
- **Level:** judge-class.
- **Depends on:** T05.
- **Owner:** approves the first marking of periods already seen.

### T43 Second fill calculation

- **Does:** an independently written fill calculation for the confirm zone, calibrated with real fills.
- **Accept when:** both calculations agree within a stated tolerance on recorded days, or each difference is explained; a known loophole planted in one is caught by the other; when a loophole is found, every conclusion released since it appeared is judged again.
- **Level:** judge-class.
- **Depends on:** T41.
- **Owner:** approves the tolerance.

### T44 Search map and slots

- **Does:** the map in [research.md](../design/research.md) and the slot allocation: half to untried cells the program draws at random, half to open questions with a cap per direction, never by backtest performance.
- **Accept when:** the draw is reproducible from a recorded seed; no slot depends on performance; the agent count is reported beside the number of independent directions.
- **Level:** judge-class.
- **Depends on:** T05.
- **Owner:** approves the cells and the caps.

### T45 Planted effects check "no effect"

- **Does:** plants an effect of the stated smallest size into a copy of the exploration data and reruns the explorer's analysis.
- **Accept when:** a "no effect" whose planted effect is not found goes back; plants never touch sealed data.
- **Level:** judge-class.
- **Depends on:** T44.
- **Owner:** approves.

### T46 Dedupe by behaviour

- **Does:** counts directions whose signals or trades correlate highly as one.
- **Accept when:** an idea written two ways counts once (fact: the candidate loop dedupes by a formula hash today, `research/candidate_loop/runner.py:95`); the threshold is stated.
- **Level:** judge-class.
- **Depends on:** T44.
- **Owner:** approves the threshold.

### T47 Scheduler and budgets

- **Does:** a program outside interactive sessions that starts the existing Claude Code or Codex in the Layer 1 environment, one task card per agent, with budgets enforced.
- **Accept when:** an agent stops when its card's budget is spent; the daily total holds; agents communicate only through the ledger; a direction closes after two rounds without an answer, and three swarm-wide rounds without an answer pause the swarm for the owner.
- **Level:** operations.
- **Depends on:** T07, T40, T41, T44.
- **Owner:** approves the daily total. Data: the compute available, and whether the swarm would share a database with live recording.

### T48 Swarm against a single agent

- **Does:** runs the swarm and a single agent with the same budget on the same research exam.
- **Accept when:** the swarm is used only if it has no more false passes and finds more true signals.
- **Level:** other.
- **Depends on:** T29, T47.
- **Owner:** sees the result.

### T49 Research-to-live parity

- **Does:** counts a live rewrite of a confirmed strategy as the same strategy only if it reproduces the research version's trades on the same data.
- **Accept when:** a mismatch blocks the rewrite; the comparison runs in replay (T09).
- **Level:** money-class.
- **Depends on:** T09.
- **Owner:** approves each strategy that goes live.

## Quality items

Each item becomes a task card and goes through this stage's harness; its result is part of the evidence that the harness works.

- [Q13](../quality/Q13.md) research data inventory: it becomes the first content of the exposure ledger.
- [Q14](../quality/Q14.md) one strategy code for research and live.

## Exit

The stage is done when every task and item above is accepted and these numbers reach the owner's thresholds:

- questions answered per cost;
- planted traps that passed;
- swarm against a single agent on the same budget;
- agents against independent directions.

## Stop and reconsider when

- the swarm is not better than a single agent at equal budget: it is not used;
- three swarm-wide rounds without an answer pause it for the owner.

## Owner decisions in this stage

- the confirm budget of each sealed period (T40);
- isolation by account or container (T41);
- the first marking of periods already seen (T42);
- the fill tolerance (T43), the map cells and caps (T44), the thresholds of T45 and T46;
- the daily total (T47);
- each strategy that goes live (T49).
