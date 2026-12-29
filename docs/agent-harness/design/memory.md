# Layer 3: memory

Part of the [agent harness design](../README.md), which explains the marks (Fact, Earlier analysis, Talk, Inference, Proposal).

## Memory is the weakest control

- Memory is prose, the weakest of interface > static rule > runtime check > prose. Each lesson first tries to become a check; only what cannot stays as memory, with the reason written down. A correction such as "only discuss, do not implement" becomes discussion mode, not a note.
- An error found after merge gets a check at once (rule 1), not a note. Memory holds slips inside the loop, such as a wrong command or a misused tool; a slip that recurs across tasks becomes a hook or a check.
- Memory is pushed, not left to be found: each item has triggers (files touched, commands run, error messages) on which a program pushes it.
- Fact: no run invoked a skill in the two Haiku studies (0 of 42 runs that had skills available), and in the ablation 2 of 18 runs opened any of the tested agent-text files ([ablation-2026-12-09.md](../ablation-2026-12-09.md)). Inference: text that is not pushed goes unused. The feedback hooks in `.claude/hooks/` already push at the moment of an error: #820 found that in 11 of 11 sampled runs the agent wrote every file through the shell, so hooks that fired only after Edit and Write never ran, and made them run after shell commands too.

## Six kinds of memory

| Kind | Example | Written by | Kept |
|---|---|---|---|
| Ledgers | task states, errors charged to changes, error rate per model and task type, cost; research confirm budget, exposure, search map, rejections | the program only; append-only, each entry carrying the hash of the one before | outside the repository |
| Lessons | "no private copy of shared data", with its sibling list, source, why it cannot be a check, and triggers | an agent proposes, the program verifies; judge-class needs the owner | in the repository when nothing is private |
| System facts | "TMF point value 10", "night session counts to the next trading day" | the source of truth is code, configuration or the statement; memory keeps only where it is, plus a check that proves it | by content |
| Tools | scripts and commands | an agent proposes; accepted after passing tests in a clean environment, otherwise quarantined | the repository |
| Work state | a task card's progress | the program, from fixed fields | the worktree, not committed |
| Owner decisions | approvals, releases and task-level decisions | the owner only, or approved by the owner; with scope, date and what it replaces | outside the repository |

- One fact per file, so dedupe, expiry and references are simple. The program generates the index, which holds locations only.
- Lessons describe a class, not an incident: "every reader of symbol data uses the one shared instance", not "the 2026-12-22 multiplier was wrong". The sibling list comes from question 4.

## Who writes and who reads

- Agents only propose, into a staging area; an item takes effect when the program has verified it. No agent changes another agent's memory.
- Memory that loosens a check, such as "this test is flaky, skip it", is judge-class and needs the owner; otherwise memory becomes a way around the judge.
- Owner decisions are only what the owner said or approved explicitly; what an agent infers from a conversation does not count.
- The start package is assembled by the program: stable parts first (project rules, module notes generated from checks), changing parts last (triggered lessons, task card, last rounds), so the prompt cache works; the total size is capped.
- Research: explorers get only their own direction's history plus shared tool and data notes. The planner gets summaries the program generates from fixed ledger fields, never summaries written by a model. Data periods that appear in a summary go into the exposure ledger.
- Agents do not browse memory; the program pushes the few items needed.

## Keeping memory correct

- Each item carries its source, a check that reproduces it, a date, its scope and the files it depends on.
- When a dependency changes, the item is marked stale and its check is rerun; without a check it expires.
- Memory that conflicts with code or checks loses, and the memory is corrected.
- Content from outside (web pages, data files, other agents' output) is data, not instruction, and is quarantined before it enters memory.
- Workarounds for one model version are re-evaluated when the model changes ([outer-loop.md](outer-loop.md)).

## Daily consolidation by a program

- Merge duplicates, mark stale items, rerun the checks of system facts.
- Archive, never delete, items not triggered for a long time and tools nobody uses.
- Propose a check for slips that recur across tasks.
- Rejections never expire by themselves; they reopen only within their stated scope.
- Memory that cannot be read is an error, never skipped silently. Fact: when the query for earlier formulas fails, the candidate loop logs a warning and dedupes within the batch only (`research/candidate_loop/runner.py:166`); inference: formulas rejected before can then be tested again.

## Compaction and handover

- When a long task is compacted, fixed fields stay word for word: task card, each acceptance condition and its state, evidence locations, the owner's decisions in this task, open questions, the last rounds.
- Long output goes to files (Layer 1) and old tool results are cleared. Talk: context editing alone gave +29% and with memory +39% on the speaker's evaluation.
- **Handover test:** the program sometimes replaces the agent in mid-task with a fresh one that gets only the work state, and records repeated work and broken decisions. This measures compaction objectively.

## Metrics

| Metric | Guards against |
|---|---|
| recurrence: new errors of a kind already in memory or checks (earlier analysis: 15 of 26) | notes that change nothing |
| checks added against notes added | notes instead of checks |
| push hit rate: pushed items that mattered to the task | pushing everything; a start package that keeps growing |
| memory error rate: items later shown wrong | wrong memory, which is worse than none |
| handover: repeated work, broken decisions | compaction losing what matters |

- Memory itself must pass the exam: the same items and budget with and without memory. It is kept only when correctness does not drop and cost falls, or correctness rises. Earlier analysis: with and without tools, agents solved 6 of 8 tasks alike; neither tools nor memory can be assumed to help.

## The public repository boundary

- In the repository: checks, tools, module notes generated from checks, lessons with nothing private in them.
- Outside: all ledgers, the search map, the exposure ledger, confirmed strategies, owner decisions, operator notes, and anything with live results, accounts or hosts. The private index stays outside too, so file names leak nothing.
- Every write is scanned for secrets by a program. Account data never enters memory ([reference.md](reference.md)).
- Fact: the incident inventory cites private operator notes without naming them (`docs/incidents/incident_inventory.yaml:19`); the bar-study ledger and the held-out access ledger are written under the evidence root (`src/hft_platform/alpha/evidence.py:116`), and governed runs refuse its default. Where the private store lives and how it is backed up is open; it holds the ledgers that define what is correct, so losing it loses the record.
