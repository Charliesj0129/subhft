# Stage 0 report (2026-12-26)

Part of the [agent harness](README.md). State of every task of [stage 0](stages/stage-0.md), and what the owner still decides. Nothing is merged; the work is on branch `feat/agent-harness-stage0`.

| Task | State | Result | Waits for |
|---|---|---|---|
| T01 baseline | partial | [baseline.md](baseline.md), [baseline-earlier-numbers.md](baseline-earlier-numbers.md): 31.5% of changes to `src/` were later touched by a fix | spot check; levels (T02) |
| T51 cost definition | approved 2026-12-26 | [kernel.md](design/kernel.md) | nothing |
| T52 harness v0 | built, restore of tracked files proven | [harness-v0.md](harness-v0.md) | which local settings belong to v0 |
| T53 exam v0 | run once: 18 of 20 solved, four of them graded with new probes | [exam-v0.md](exam-v0.md) | the four regraded items |
| T54 incident classes | draft | [incident-classes.md](incident-classes.md) | spot check |
| T20 gate map | draft | [gate-map.md](gate-map.md) | review of the gaps |
| Q13 data inventory | done outside the repository | [method](research-inventory-method.md): 0 known clean days in existing data | acceptance |

## Exit numbers

| Number | Value | Proposed threshold |
|---|---|---|
| error rate after merge | 31.5% of 222 changes, by SZZ | the owner's spot check of 20 attributions finds at least 16 right |
| cost per correct task | USD 48.14 of model tokens at list price per correct change touching `src/`, December 2026 ([baseline-cost.md](baseline-cost.md)); compute and Codex not counted | computed, with what is missing stated |
| harness v0 on exam v0 | 18 of 20 solved, about USD 46 with repeats; three runs have no saved log ([exam-v0.md](exam-v0.md)) | score and cost recorded for every item |
| incidents per trigger | in [incident-classes.md](incident-classes.md) | spot check of 10 records finds at most 1 wrong |
| gate map | 5 of 8 classes have no control | gaps reviewed |

The thresholds are proposals. Stage 0 is therefore not done. The owner approved the start of stage 1 on the same day.

## Decided by the owner (2026-12-26)

- T51: the cost proposal of [kernel.md](design/kernel.md) holds. The owner's time and incident losses are recorded beside the cost, not added.
- T53: Opus, each item once, at most $100 in total; two items run first to estimate the total, and the run stops at the limit.
- T01: the local Claude Code run records may be read; only totals leave them.
- T05: the private store is `~/hft_harness_private`, backed up daily to `~/hft_archive` on the same machine.
- Stage 1 may start, with thresholds proposed by the agent. Judge-class results stay on a branch until the owner has reviewed them.

Still open: which local settings belong to v0, the spot checks, and the thresholds above.

## Decisions asked on 2026-12-26

1. T51: accept the cost proposal of kernel.md, or change it.
2. T53: model, repetitions and budget. Known cost: 60 Haiku runs cost $8.04 in the study of 2026-12-10. No Opus price per run is measured.
3. T01: which agent run records may be read.
4. T52: whether the private archive of 2026-12-26 is v0.
5. The spot checks of T01, T54 and T20, and the thresholds above.
6. Approval of stage 1 and its thresholds, and where the private ledger store lives (T05).

## Found on the way

- An empty `/tmp/.git` on the development machine makes two hook tests of `make harness-check` fail (786 of 788 pass). With another `TMPDIR` all 788 pass.
- While building the inventory an agent printed fields of one trial result by mistake; the trial family is marked seen.
- 46 test files run in no CI job; T16 (stage 2) blocks new ones.
