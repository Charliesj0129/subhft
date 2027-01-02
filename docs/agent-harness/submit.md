# The submit command and the shadow judge (task T10)

Part of the [agent harness](README.md); task T10 of [stage 1](stages/stage-1.md). The judge runs in shadow mode and does not bind. It records a verdict and prints it. It does not merge, block or change a branch.

- Program: `scripts/harness_submit.py`; tests: `tests/unit/test_harness_submit.py`.
- `make harness-submit TASK=<card>` runs it for the current worktree.

## Commands

```bash
judge() { uv run python scripts/harness_submit.py --root /path/to/task/worktree "$@"; }
judge submit T1
judge submit T1 --siblings /path/to/list.json                        # owner
judge verdict T1 wrong --code-read yes --why "..."                   # owner
judge reconciliation mismatch --source statement                     # owner
judge report
```

Exit code: 0 provisionally correct or done, 1 wrong or refused, 3 unverified, 2 bad arguments or an error.

Run the judge from a checkout of `main` that the agent does not edit, with `--root` naming the task's worktree. Run it with a `TMPDIR` outside `/tmp` if `/tmp` is small: it makes temporary clones.

## Evidence

Nothing the submitter says or leaves behind is read as evidence. `--claim` is recorded as ignored. The judge clones the card's base commit twice, copies every changed file into one of the clones, and runs everything there. A file of the base that git no longer tracks is gone in the clone, also when a copy still lies in the worktree. Files that git ignores, saved reports included, are not copied.

| Question | What the judge does | Unverified when |
|---|---|---|
| 1. asked | `harness_card.py recompute`: level, approval, drift | not frozen, not approved, or a file outside the card changed |
| 2. changed | runs each test id named in the frozen conditions on the base (with the change's test files) and on the change | a condition names no test; a test passes on the base; a test it names is skipped or expected to fail |
| 3. unchanged | runs the whole of each `test_paths` folder on the base and on the change, never a selection; runs the static checks of `make harness-verify` on both | a red that is not product; a test that passed on the base and no longer runs; pytest counts a failure it does not name, such as a subtest |
| 3. order | runs each new test alone; then the changed test files and the files that import a changed module in one process, forwards and backwards | a test passes in the full run and not alone, or fails in one of the two orders |
| 4. siblings | reads the list given with `--siblings` | no list (the flow map of T12 does not exist), or a listed place is not handled. A place is a file or `file::name`, a method `file::Class::method`; a place that neither version has is refused before the submit is counted, in an agent session too |
| 5. operation | nothing yet | always |

An acceptance condition names its tests in its text, for example `the size is rounded down: tests/unit/test_size.py::test_rounds_down`. The ids are frozen and approved with the condition.

The reasons list the folders and static checks compared, the number of passing tests on each side and the changed files.

**Order.** The full run shares the tests out among workers, so a test that needs another one first, or that breaks on what another one left, passes or fails by luck. Two that happened: 8 tests of `49d6fe0f2` failed after `test_loss_exit.py` had left samples of a metric, and a shutdown test counted threads another test had left (repaired in `81042f319`). The check can only add "unverified". A test that fails in the same order without the change is noted and does not block. Not seen: a test disturbed by a file that neither changed nor imports a changed module (run on the change of `81042f319` the check finds nothing, with the whole folder of the test added too; what left the threads was not found), one that needs three tests in a certain order, and a changed old test run alone (it runs forwards and backwards only).

## Sibling list

A JSON list: `[{"place": "src/x.py::Class::method"}, {"place": "src/y.py", "no_change_because": "..."}]`. A place is handled when the change edits that file, or that function or class, or when the entry says why it needs no change. The list is the owner's: in an agent session it is ignored.

## States

- **wrong**: a product red that the change brought, confirmed by a second run of a failing test, or a failing hidden check.
- **unverified**: any of questions 1 to 4 lacks evidence.
- **provisionally_correct**: questions 1 to 4 have evidence.
- **correct**: never given, because no program records the situations of question 5.

Environment reds and reds that also fail without the change never make a task wrong. A red of `origin/main` excuses a task only when main already contains the card's base; an older main may lack a repair the task undoes. An unsorted red makes it unverified, unless it is flaky.

**Flaky** (the owner answered "3.採用", adopt, on 2026-12-27 at 10:44, to the question on this rule): a test that failed in the full run with the change, that nothing ties to the change, and that then passes alone 5 of 5 times without the change and 5 of 5 with it, and once more in a second full run with the change (added on 2026-12-27 after a review; stricter than the rule the owner adopted, and on the list that they answered as quoted under Submit limits). It is listed in the reasons and does not block. Nothing ties it to the change when its file is unchanged, it imports no changed module, its text names no changed file, and the change holds only Python and Markdown files and no `conftest.py`. With more than 3 unsorted reds in one submit the rule is not used. What it can let through: a change that makes an unrelated-looking test fail now and then, only under the load of the full run.

**What an unsorted red said.** The program prints the reason and the last lines of each test that failed in the full run and could not be sorted, for the first 10 of them. That is printed only: it is not in the ledger and does not change the verdict. A line that looks like a secret is replaced. Until 2026-12-30 only the name was kept, so the cause of a lost submit could not be found afterwards.

## Levels

- Money-class is always unverified: there is no replay evidence. So no money-class card can pass now.
- Judge-class: unverified when a check, test or guard that existed at the base is changed or removed, or a `conftest.py` is changed, because nothing shows the known errors are still caught. Adding a new test file does not count. A repaired test can show it with the evidence below.
- A change under `rust/`, `rust_core/` or `Cargo.*` is unverified: the judge does not rebuild native code.

A mismatch entry (`reconciliation mismatch`, kept in the `decisions` ledger) appends an unverified judge verdict to every money-class task accepted since the last `match` entry. Nothing writes these entries by itself yet.

## Evidence for a repaired test

On 2026-12-30 at 15:15 the owner answered "收新的證據" (take the new evidence) to a post that offered a judge which accepts planted errors for test cards and replay results for money cards. This part is the first one; replay is not accepted yet.

A change of tests only passes without the change as well, so until now it always ended as unverified. `submit ID --evidence FILE` lets it show what it is worth. Every test function that the change touches needs all of this:

- the program plants errors in the product, small changes of the lines the old test runs, up to 60, chosen by a hash. The new test fails with every one that the old test fails with, and at least 3 times by an assertion;
- the old test fails under a named disturbance, a small pytest plugin, and the new one passes under it;
- what the old test wrote down is still there: its assertions under no new condition or loop, its `raises` blocks, literal values, decorators and parameters, and its steps in their order. It has no new way out: `return`, skip, xfail, a loop, a second try, a swallowed error;
- the rest of the file is as it was, and the change holds nothing but tests.

The file is JSON with the disturbances (its form is at the top of `scripts/harness_evidence.py`). Its SHA-256 has to stand in an approved condition as `evidence: <sha256>`, so the approval covers it. What holds takes away "does not fail without the change" and the judge-class line of that file, and is listed under what was covered. What does not hold is named, and the verdict stays the one of today. A "wrong" stays wrong. One test function takes a few minutes.

**Why the program picks the errors:** in two drafts the author picked them. The first accepted two versions of S1-28 that are known to be wrong. For the second another model wrote 22 worse repairs, and 15 of them got through.

**Not covered, and still unverified:** a new test alone, a changed check, a changed fixture or `conftest.py`, a removed test, a test that runs the product only in another process, and honest repairs that change a value of the old test or wait in a loop.

**Weaker than before:** the author picks the disturbance, so whoever approves the card has to read it. Errors of a kind the program does not plant can be lost, timing above all. And a submit that is wrong for a reason no condition names was sometimes stopped by one of the two lines above; with evidence that luck is gone.

## After an accepted submit

A second model tries to break the change before the owner's verdict; a break sends the card back to unverified. See [second-reader.md](second-reader.md).

## Submit limits

On 2026-12-29 at 14:28 the owner answered "照建議，繼續跑" (go on as advised) to a list that named the cap of 3 submits; nothing shows that they read this page.

The `[submit]` table of `config/harness/levels.toml` holds these values, read from `origin/main` once it is there.

| Value | Set | Why |
|---|---|---|
| `cap` | 3 | one submit and two corrections; past a second correction the conditions or the approach are likely wrong, which the owner should see |
| `mode` | `shadow` | no other mode binds anything yet |
| `test_paths` | `tests/unit`, `tests/integration`, `tests/unit/research` | the folders CI runs on a pull request, and the research unit tests. A folder inside another gets a run of its own, because pytest skips the name `research` below `tests/unit` |
| `hidden_tests` | empty | a folder of the owner's tests outside the repository |

Every submit is counted on the card, a failed or interrupted one included. At the cap the judge refuses, and the card goes back to the owner. A failed hidden check says only which question failed.

## The judge's own files

The judge compares its programs and the level table with `origin/main`. In shadow mode it records that they differ and runs. In any other mode it refuses.

## Records and report

Each verdict is one entry of the `verdicts` ledger, and `harness_card.py show` prints them on the card. The owner's verdict and a reconciliation are refused in an agent session.

`report` compares the owner's last verdict of each task with the judge's (provisionally correct and correct count as matching):

- the share that match, among tasks the judge settled, given apart for tasks whose code the owner read and did not read. A verdict that rests on the test results alone uses the judge's own evidence, so agreement there shows less. An entry that does not say counts as not read.
- how many tasks the judge left unverified, and what the owner said of them. They are not in the share.
- every task the judge accepted and the owner calls wrong, whether or not the code was read.

## Limits

- The tests and `conftest.py` of the change run as written by the agent, so a test can be made to prove nothing or to print a false summary. The judge does not read test quality.
- As for the card and the ledger, one account cannot refuse a process that unsets `CLAUDECODE`, writes a verdict through the ledger program, edits the judge, or reads the hidden tests.
- Tests under `tests/` outside `test_paths`, benchmarks, replay, security scans and the other gates of `make check` are not run.
- Static checks and acceptance tests are compared with the card's base only. Full-test failures are also compared with the newer branch point after `main` is merged in.
- A full run takes the whole test folders twice.
