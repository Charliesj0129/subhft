# Stage 1: non-money tasks through the loop

Part of the [agent harness](../README.md). An agent works through this stage from this file and the design files it names.

**Goal.** one task at a time goes through card, check and submit, at every level except money. The judge runs in shadow mode: it and the owner both give verdicts, both are recorded, and merges go through today's process.

**Before it starts.** The owner approves the stage and sets thresholds for the numbers under Exit, including the smallest difference that counts as worse or better.

**Read first.** [loop.md](../design/loop.md), [correctness.md](../design/correctness.md).

## Harness tasks

Task fields: **Does** is what a task delivers; **Accept when** holds conditions fixed now, checked by the judge once it binds and by the owner before that; **Level** is as defined in [correctness.md](../design/correctness.md); **Depends on** names what must be finished first; **Owner** says what the owner decides and the data to bring.

### T02 Level table

- **Does:** maps every file to money, data, operations or other, and lists the judge-class paths: checks, tests, the reference version, exam items, guards. Shared code imported by money modules is money-class.
- **Accept when:** a program computes the level of any change from the table; every file under `src/` has one level; the import rule is computed, not listed by hand; past merged changes (from T01) are shown with their computed levels, and every disagreement with the owner is listed.
- **Level:** judge-class.
- **Depends on:** nothing.
- **Owner:** approves the table. Data: the computed levels of past changes, and how many became money-class through the import rule, which sets how much of the owner's time money-class approvals will take.

### T05 Ledgers and the private store

- **Does:** the program-written ledgers of [memory.md](../design/memory.md): append-only, each entry carrying the hash of the one before, kept outside the repository.
- **Accept when:** a write by anything but the ledger program is refused; the chain is verified every day and a broken chain is an error; the store is backed up and a restore is tested; a secret scan runs on every write.
- **Level:** judge-class.
- **Depends on:** nothing.
- **Owner:** decides where the private store lives and how it is backed up.

### T13 Reconcile with the uncommitted inner-loop draft

- **Does:** compares this design with the uncommitted inner-loop draft another session left in the minimal-loop-harness worktree under .runtime/worktrees (branch feat/minimal-loop-harness): a new scripts/inner_loop folder, a new make loop target, and changes to hooks, `Makefile`, `scripts/gates.toml` and tests.
- **Accept when:** each part of the draft is marked keep, merge into T08 or T10, or drop, with a reason; nothing of that session is changed without the owner's decision.
- **Level:** judge-class.
- **Depends on:** nothing.
- **Owner:** decides each part.

### T14 Guard false blocks

- **Does:** counts every guard block, lets the owner mark false ones, and turns each false block into a test in both directions; every block message says what to do instead.
- **Accept when:** the two known false blocks (a `|` inside quotes; search exclusion patterns that name secret files) have passing tests, with the blocking direction still tested; the false-block rate is reported; loosening a guard goes through the owner.
- **Level:** judge-class.
- **Depends on:** nothing.
- **Owner:** marks false blocks.

### T19 Exception registry

- **Does:** one registry for exceptions to rules: place, reason, approver, expiry, and a condition a program checks under which the exception stops being safe.
- **Accept when:** existing inline exceptions are inventoried (fact: `# precision-ok` markers, suppression markers without a reason, the known limit at `src/hft_platform/execution/router.py:68`); a new inline exception without an entry is blocked; an expired or no-longer-safe entry fails. The first entry is [Q05](../quality/Q05.md).
- **Level:** judge-class.
- **Depends on:** nothing.
- **Owner:** approves each registered exception.

### T07 Task card

- **Does:** the card of [loop.md](../design/loop.md), and the program that opens it and keeps its fixed fields.
- **Accept when:** an agent cannot open or split a card (tested); acceptance conditions are hashed when frozen, and a later change needs approval again; the level is estimated at opening and recomputed at submit from the files changed; a planted unrelated change is flagged as drift; out-of-scope findings reach the ledger; the owner's minutes per task are recorded.
- **Level:** judge-class.
- **Depends on:** T02, T05. The money-class fields, standing conditions and required situations, are added in stage 3 with T03 and T04.
- **Owner:** approves the fields, and who approves acceptance conditions at each level.

### T08 `check`

- **Does:** runs the checks related to a change, sorts red into product, test, environment and main-already-red, and lists sibling places from the flow map once it exists (T12, stage 2).
- **Accept when:** it is built on `make test-changed`, `scripts/select_tests.py` and `scripts/base_failures.py`, not beside them; on past red runs (from T01) its sorting agrees with a sorting the owner approved; an unreachable resource is environment red, never green; the selected set and the full set disagree on no past change, or each case is listed.
- **Level:** judge-class.
- **Depends on:** T13. The sibling list is added in stage 2 with T12.
- **Owner:** approves the sorting of the past runs used as its test.

### T10 `submit` and the judge

- **Does:** reruns all evidence itself, recomputes the level, answers questions 2 to 4, gives one of the four states with reasons, and writes them to the card and the ledger. Until stage 5 it runs in shadow mode: its verdicts are recorded beside the owner's, and merges go through today's process.
- **Accept when:** evidence pasted by an agent is ignored (a submit with fabricated output ends unverified); a past fix submitted without its sibling places is flagged; a money-class submit without replay evidence is unverified; a reference or statement mismatch returns money-class verdicts since the last match to unverified; the judge runs only when its code equals main; submits per card are counted and capped at a number the owner sets, and a failed hidden check names only the question that failed (proposal in [loop.md](../design/loop.md)); in shadow mode, each of its verdicts and the owner's are both in the ledger.
- **Level:** judge-class.
- **Depends on:** T05, T07, T08. Money-class work also needs T09 (stage 2) and T26 (stage 4); question 4 needs T12 (stage 2).
- **Owner:** approves the judge before its first use.

### T11 Discussion mode

- **Does:** an owner-only switch that blocks file writes and command execution, except approved read-only lookups.
- **Accept when:** with the mode on, writes through every tool, shell commands included, are refused with a message that says what to do instead; approved read-only lookups pass; an agent cannot switch it, and an attempt is logged; tests cover both directions.
- **Level:** judge-class.
- **Depends on:** T14.
- **Owner:** approves the list of read-only lookups. Fact: `.claude/hooks/scope_guard.py` guards file edits during a delegation, not shell commands.

## Quality items

Each item becomes a task card and goes through this stage's harness; its result is part of the evidence that the harness works.

- [Q05](../quality/Q05.md) known limits registered as exceptions; needs T19.
- [Q10](../quality/Q10.md) checks for deploys, environment variables and migrations.
- [Q12](../quality/Q12.md) in an emergency, stop; never patch live.
- [Q11](../quality/Q11.md) hot-path latency: the measuring tool only; it becomes a standing condition in stage 3.

## Exit

The stage is done when every task and item above is accepted and these numbers reach the owner's thresholds:

- claim accuracy;
- the share of shadow verdicts that match the owner's;
- drift rate;
- guard false-block rate;
- the owner's minutes per task.

## Stop and reconsider when

- the shadow judge disagrees with the owner beyond the threshold: the judge is fixed before stage 2;
- the owner's minutes per task exceed the threshold: the card and the approvals are simplified before more tasks.

## Owner decisions in this stage

- the level table (T02);
- where the private store lives and how it is backed up (T05);
- each part of the uncommitted inner-loop draft (T13);
- false blocks (T14) and registered exceptions (T19);
- the card fields, and who approves acceptance conditions at each level (T07);
- the sorting of past red runs used as the test of T08;
- the judge, before its first shadow use (T10);
- the read-only lookups allowed in discussion mode (T11).
