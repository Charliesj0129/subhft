# Open questions and outside evidence

Part of the [agent harness design](../README.md), which explains the marks (Fact, Earlier analysis, Talk, Inference, Proposal).

## Earlier analysis, to be re-derived by T01

Verdict on each number: [baseline.md](../baseline.md) and [baseline-earlier-numbers.md](../baseline-earlier-numbers.md).

- 25 to 26 of 43 past cases (33 of them fixes) missed the same fault in a sibling place; 15 of 26 later defects were of a known kind, and old checks caught 2 of those 15.
- Agents spent 78 to 86% of their run time waiting for commands; the median green CI run took 22.4 minutes.
- 60 of 74 nightly runs were red; that 45 of them had no product reason is not reproducible from job names; 46 test files ran in no CI job; noise from `os.fsync` broke 9 test functions in 6 files; 4 drill logs passed although the ClickHouse login had failed.
- 25 of 107 PR CI runs were red; 4 of 15 self-declared completions were wrong, all from two vaguely written tasks (no record of the 15 found); with and without tools, agents solved 6 of 8 tasks alike.
- Making shared symbol metadata a required argument touches about 18 places in product code and about 718 constructor calls in tests.

## Talks, not verified

- 16 agents built a compiler in parallel with GCC as the oracle; 20 equal agents in Cursor's flat swarm worked like two or three and made only small, safe changes.
- Multi-agent work costs about 15 times the tokens of a chat.
- Context editing +29%, with memory +39%, on the speaker's evaluation.
- An automated research system (Sakana's AI Scientist) fabricated logs.
- About 0.5% of automated changes were reverted; the XLA optimisation pipeline kept human approval.

## Open questions

- How new trading days are split between paper trading and new sealed periods.
- Where the private store lives and how it is backed up.
- What one exam run costs, and how much the two stages save.
- The spot-audit sample size and the auto-merge thresholds (after the baseline).
- Whether compute suffices for a large swarm, and whether the swarm would share a database with live recording.
- Whether a swarm beats a single agent here.
- How far the asyncio code can be made deterministic, and whether to try.
- TLA+ for the order life cycle: cost and benefit not estimated.
- Which error classes the existing gates cover (T20).
- The state of the current agent memory and settings, not reviewed.
- The owner's approval time as a bottleneck, not estimated.
- Another session left an uncommitted inner-loop draft in this worktree: a change-scoped verifier behind a new make loop target, with seven statuses (checking, verified, failed, uncovered, incomplete, stale, stopped). It overlaps `check` and `submit`; it was read for comparison only, not reviewed, and is reconciled in T13.
- The provisional command name `brief` clashes with `scripts/brief.py` (T06).
- Whether the owner's time counts as cost, and the owner's thresholds for approvals ([kernel.md](kernel.md)).
- The rest of the cost definition, proposed in [kernel.md](kernel.md) (T51).
- The exit thresholds of each stage, set by the owner before the stage starts.
- Submit limits, proposed in [loop.md](loop.md).
- The method for listing sibling places, proposed in [correctness.md](correctness.md).
- Whether the quality items move into `ROADMAP.md` and the unit documents of `docs/roadmap/p0/`. Their unit mapping rests on each unit's title and opening paragraph only.
