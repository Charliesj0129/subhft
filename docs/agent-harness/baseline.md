# Baseline: first measurement (2026-12-26)

Part of the [agent harness](README.md): the first run of task T01 in [stage 0](stages/stage-0.md). Scripts and raw records are kept outside the repository; this file holds the method and the totals.

**Status:** partial. Measured: the error rate after merge, CI red rates and model use, and a first attempt at re-deriving the earlier-analysis numbers. Open: the owner's spot check of the attribution sample, numbers per level (needs T02), and cost in money (needs T51).

## Error rate after merge

Method (SZZ), on `origin/main` at `bedcf5beb`:

- A change is a first-parent commit on main. Every commit reachable from main maps to the first-parent commit that brought it in, so a pull request merged with a merge commit is one change.
- A fix is a change from 2026-06-01 on whose subject starts with "fix", or the merge of a branch whose name starts with "fix".
- For each file under `src/` that a fix changes, every old-side hunk of `git diff -U0 -M F^ F` is blamed at `F^` with `git blame -w`, skipping blank lines. Every change other than the fix that a blamed line maps to counts as wrong.
- A merge-month cohort is the changes merged in one calendar month. Its error rate is its wrong changes divided by its changes that touched `src/`.

| Merged | Changes touching `src/` | Later touched by a fix | Share |
|---|---|---|---|
| 2026-06 | 10 | 2 | 20% |
| 2026-07 | 10 | 6 | 60% |
| 2026-08 | 38 | 13 | 34% |
| 2026-09 | 39 | 18 | 46% |
| 2026-10 | 56 | 19 | 34% |
| 2026-11 | 36 | 8 | 22% |
| 2026-12, to the 25th | 33 | 4 | 12% |
| Total | 222 | 70 | 31.5% |

- June to September, each observed for three months or more: 39 of 97 (40%). October to December: 31 of 125 (25%), lower partly because their errors may not have been found yet.
- Since 2026-06-01, 216 of the 520 changes on main were fixes: 104 named by subject, 112 by branch.
- Checks: the monthly counts were recomputed independently from git, and six attributions were checked by hand with `git blame`; each blamed line had been introduced by the change named.
- Limits: SZZ counts a change as wrong whenever a later fix touched its lines, even when those lines held no error; one checked pair is a fix that deleted an unused duplicate. It misses fixes that only add lines, fixes not named as fixes, and errors not yet found. The total is therefore neither an upper nor a lower bound; the owner's spot check of a sample estimates how often an attribution is right.
- A first run that ignored merge commits found 14 of 222 (6.3%): 192 of the 520 changes since June were merged with a merge commit.

## CI red rates

From `gh run list --limit 6000`: 5,844 runs, 2026-04-15 to 2026-12-25. Red means failure or timed out; cancelled runs are not red.

| Month | Pull-request runs | Red | Share | Scheduled runs | Red |
|---|---|---|---|---|---|
| 2026-06 | 139 | 33 | 24% | 35 | 30 |
| 2026-07 | 80 | 16 | 20% | 35 | 31 |
| 2026-08 | 453 | 41 | 9% | 37 | 31 |
| 2026-09 | 299 | 33 | 11% | 38 | 33 |
| 2026-10 | 1,023 | 102 | 10% | 39 | 30 |
| 2026-11 | 530 | 50 | 9% | 39 | 28 |
| 2026-12, to the 25th | 751 | 41 | 5.5% | 35 | 25 |

The scheduled `CI` workflow on main was red in 192 of its 206 runs from June to December (93%).

## Model use per correct change

- Method: tokens per model and type (input, cache creation, cache read, output) from the local Claude Code run records of this project, each assistant message counted once and only its usage fields read, divided by the month's changes minus its wrong changes above.
- The totals are not in this repository, because they come from private run records; the owner keeps them until the private store of T05 exists.
- Fact: the local records begin on 2026-11-24, so December 2026 is the only whole month. Inference: older records are removed after about 30 days, so a month that is not copied out in time cannot be measured again.
- Not counted: other tools such as Codex, and the owner's time.

## Earlier-analysis numbers

| Number as written | Where | Result |
|---|---|---|
| 60 of 74 nightly runs were red | [determinism.md](design/determinism.md), [open-questions.md](design/open-questions.md) | reproduced for the 74 scheduled runs of `CI` from 2026-10-11 to 2026-12-24, a window chosen afterwards |
| the median green CI run took 22.4 minutes | [loop.md](design/loop.md), [open-questions.md](design/open-questions.md) | not reproduced: 21.4 minutes over all 787 successful runs of `CI`; the original window is not recorded |
| 25 of 107 PR CI runs red | [outer-loop.md](design/outer-loop.md), [open-questions.md](design/open-questions.md) | not reproduced: the last 107 pull-request runs of `CI`, from 2026-12-14, had 19 red |
| about 18 places in product code and about 718 constructor calls in tests | [determinism.md](design/determinism.md), [open-questions.md](design/open-questions.md), [stage 3](stages/stage-3.md), [Q07](quality/Q07.md) | close under one definition: the seven classes that build `SymbolMetadata` themselves are constructed at 19 places in `src/` and 765 in `tests/` |
| with and without tools, agents solved 6 of 8 tasks alike | [memory.md](design/memory.md), [outer-loop.md](design/outer-loop.md), [open-questions.md](design/open-questions.md) | found in a third record, see [baseline-earlier-numbers.md](baseline-earlier-numbers.md) |

The other earlier-analysis numbers (the share of run time spent waiting, red runs not caused by the product, test files in no CI job, `os.fsync` noise, drill logs, self-declared completions, missed sibling places and recurring defects) need run records, CI job logs or classifications that are not in the repository. They stay marked as earlier analysis until T01 re-derives them.
