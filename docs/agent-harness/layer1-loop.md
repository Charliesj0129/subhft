# Layer 1: the inner loop of one session (2026-12-23)

Branch `feat/layer1-loop`, from `origin/main` 328db1d8d. The practices come from two talks: Lauren Tan on making mistakes
impossible to write, and the four-layer harness talk on the minimal loop. "Talk" below names the practice. Every number was
measured on this machine (20 cores, 29 GB, load 2 to 14) unless it says otherwise.

A tool that works is not yet a better agent. That needs a rerun of old tasks with a model, which has not been done.

Undo steps name `328db1d8d`, the commit this branch starts from. Of the seven commits with
the changes, only `dff35f472` (part 6) and `d376b171e` (part 8) revert without a conflict; the others share files with later commits. Every undo step below was carried out alone in a scratch clone; the light checks, the tests of
`make harness-check` and the tests of the parts it touches passed. The whole suite was not run after each. To drop everything, do not merge.

## A. Shorter waits, shorter output

The same commands before and after. "Characters" is what lands in the context.

| Command | Before | After | Characters before | After |
|---|---|---|---|---|
| `make test-file`, a hot-path file, new checkout | 233.3 s | 6.5 s | 183 | 212 |
| `make test-file`, a hot-path file, again | 5.3 s | 3.7 s | 171 | 212 |
| `make test-file`, `test_auto_recovery.py` | 7.4 s | 3.7 s | 238 | 207 |
| `make lint` | 0.2 s | 0.1 s | 11,003 | 112 |
| `make typecheck` | 11.5 s | 5.2 s (nothing changed here; the difference is cache and load) | 4,904 | 444 |
| `make discipline` | 13.3 s | 8.6 s (nothing changed here) | 141,896 | 389 |
| `make harness-check` | 102.4 s | 76.2 s | 9,924 | about the same |
| whole unit suite, 8 workers | 321 s and 277 s (cache change only) | 215 s | | |
| tests that import `risk/validators.py` (54 files, 960 tests) | 58.6 s | 19.1 s | | |
| type errors after an edit | `make typecheck` | 0.2 to 1.1 s, first edit 16 to 20 s | | |
| tokens at session start (`/context`) | 32.6k | 21.7k | | |

### 1. One numba cache for all checkouts (`tests/numba_cache.py`, `tests/numba_cache_switch.py`)

- **Was:** each new worktree compiled the hot-path kernels again. In the 16 earlier model runs, hot-path tests were 3,544 s of 20,566 s of waiting.
- **Now:** the cache key is the code of the module and of every platform module it imports. It lives in `~/.cache/hft-numba` (2.4 MB, 60 entries kept).
- **Also fixed for tests:** numba's own cache looks only at one file's time and size. With an inlined function in another module changed from +1 to +10, it still returned 2 instead of 11. A test covers this. Production still uses numba's own cache.
- **Talk:** make the loop fast before automating it.
- **Undo:** `git rm tests/numba_cache.py tests/numba_cache_switch.py tests/unit/test_numba_cache.py`,
  `git checkout 328db1d8d -- tests/unit/hotpath/_numba_warm.py`, and take `numba_cache_switch` out of `tests/conftest.py` (the import and
  the `install()` line). `~/.cache/hft-numba` can be deleted at any time.
- **Undo 1, 2 and 3 together:** `git checkout 328db1d8d -- tests/conftest.py tests/unit/hotpath/_numba_warm.py` and `git rm` the three
  modules (`numba_cache` with `numba_cache_switch`, `fast_yaml`, `named_files`) with their three tests.

### 2. The C YAML parser in tests (`tests/fast_yaml.py`)

- **Was:** 74% of the time of the risk tests was the Python YAML parser, reading `config/symbols.yaml` several times per engine.
- **Now:** `yaml.safe_load` uses libyaml in tests. All 157 tracked YAML files read the same, value and type; errors keep their text.
- **Undo:** take `fast_yaml` out of `tests/conftest.py` (the import and the `install()` line) and delete
  `test_tests_use_the_fast_parser_where_it_is_available`. Keep the rest of its test file: `test_named_files.py` uses it.

### 3. Named files only (`tests/named_files.py`)

- **Was:** pytest listed all of `tests/unit` once per file argument: 13 s for 54 files, in every worker.
- **Now:** 1.6 s, same 960 tests.
- **Undo:** take `named_files` out of `tests/conftest.py` (the import and the two hook lines) and
  `git rm tests/named_files.py tests/unit/test_named_files.py`.

### 4. `make test-changed` (`scripts/select_tests.py`)

Runs the unit tests that import what the branch changed, or `FILES="..."`. An earlier study measured the import match at 89%
of the test files that proved a change (25 tasks), so it does not replace the whole suite.

When tests fail, `scripts/base_failures.py` runs the failing ones again in a temporary clone of the branch point and marks those
that fail there for the same reason. Before, 6 of 11 sampled runs stashed their own work or unpacked the old tree to find that out.

### 5. Summaries by default (`scripts/brief.py`)

- **Now:** `test-file`, `test-node`, `test-changed`, `test`, `lint`, `format-check`, `typecheck`, `discipline` and the new `make diff` print a summary and the path of the whole output in `.runtime/brief/` (last 100 kept).
- **Causes are kept:** replayed on 27 real failing logs, 278,329 characters became 78,350, and no failure name or first reason was lost. The first version did lose some in one log; that is why a long list now keeps the first reason of every failure.
- **Whole output:** `FULL=1 make ...`. CI always prints everything.
- **Talk:** the context is sent again every turn, so output must be short.
- **Undo:** set `BRIEF :=` to nothing in the Makefile.

### 6. Types right after an edit (`.claude/hooks/type_feedback.py`)

- **Now:** a mypy daemon per checkout reports each new error once, also in the files that use the edited one. Renaming `PriceCodec` showed all 8 users in 1.1 s.
- **Cost:** about 600 MB per checkout while it runs; it stops after 10 idle minutes.
- **Undo:** remove the `type_feedback` entry from `.claude/settings.json`.

### 7. The same feedback after a shell command (`.claude/hooks/bash_feedback.py`)

- **Was:** the discipline, comment and type feedback ran after Edit and Write only. In 11 of 11 sampled runs (Opus 5.6, low effort) every file was written with a shell command, so none of it ever ran.
- **Now:** after each shell command, the Python files whose time or size moved get that feedback. A new unit test or research tool is also checked against its registry.
  The first platform edit of a session also names `make test-changed`, which 1 of 14 sampled runs had found.
- **Cost:** 0.1 s when nothing changed; about 15 s for the first platform edit (mypy daemon start), 3.5 s when a new test file changed.
- **Undo:** remove the `bash_feedback` entry from `.claude/settings.json`.

### 7. Smaller start (`.claude/context-diet.json`, `scripts/local_settings.py`)

Applied to this worktree only. It turns off the claude.ai connectors and the design plugin, and leaves 33 skills this project
never used available by typing their name only. Of the drop since the last study (39.6k), 7k is a shorter memory index, which
is someone else's work; this file accounts for 32.6k to 21.7k.

```bash
python3 scripts/local_settings.py apply  <checkout> .claude/context-diet.json
python3 scripts/local_settings.py revert <checkout>
```

### Not done

- `make harness-check` still takes 76 s; 34 s of it is the P0 test list, which must run in one process to prove that nothing was skipped.
- Whether shorter output (5) and the smaller start (7) keep the old tasks solved needs model runs: 8 old tasks twice, 16 runs, about 18 USD at the earlier study's price of 1.10 USD per run. Waiting for approval.

## B. Mistakes that can no longer be written

### 8. One way to replace the metrics registry in tests (`tests/metrics_registry.py`)

- **Why this API:** 3 of the 20 trading-code fixes in the 63 studied cases were about metrics (f12df244c, f3807f08a, 028b7e2a3), and tests are allowed ground.
- **Was:** 70 hand-written resets in 27 files, in several forms. Saving the old registry and putting it back leaves one that is not exported, and a later test in the same worker fails. One of two whole-suite runs failed this way. Running `test_module_collectors_exported.py` or `test_critical_metric_drivers.py` before the recorder test failed every time.
- **Now:** `new_metrics()`, `reset_metrics()`, `stand_in_metrics(fake)`. All tests moved, 0 bypasses left, both orders pass, and `make test-quality-pattern-check` (already in CI) rejects six forms of bypass.
- **Talk:** one entry point, then ban the way around it.
- **Undo:** `git revert d376b171e`; this commit reverts without a conflict.

### 9. Rule messages that say what, why and what instead

- **Was:** most messages only named the rule, for example "pandas import on hot path (too slow)". Two pointed to things that do not exist: `BrokerProtocol` and "Law 4".
- **Now:** all 15 rule messages of `check_discipline.py` except the two that were already complete (O001, T001), and those of `check_suppressions`, `arch_conformance_gate`, `check_test_naming` and `check_test_assertions`. A test runs a violation of 13 rules and checks reason and remedy, and that the named helpers exist.
- **New ones blocked first:** an `except` that drops an error without a trace (237), or a broad one in a core module that does not even log (66), blocks when a file has more of them than `scripts/silent_except_baseline.json` allows. The 303 old ones stay as advice. A broad `except` that logs is still allowed, because rule T001 demands one in thread loops.
- **Not cleaned:** the old 303 are in trading code, so removing them can change behaviour.
- **Undo the block only:** delete the line `"HFT-D004",` from `_BLOCKING_RULES` and the test
  `test_one_silent_except_more_than_the_baseline_blocks`.
- **Undo all of it:** `git rm scripts/silent_except_baseline.json tests/unit/test_discipline_messages.py` and `git checkout 328db1d8d --`
  `scripts/check_discipline.py scripts/arch_conformance_gate.py scripts/check_suppressions.py scripts/check_test_assertions.py`
  `scripts/check_test_naming.py scripts/gates.toml scripts/ratchet_baselines.toml`.
- **Talk:** a lint message is the instruction the agent reads at the right moment; block new cases first, then clean.

### 10. Import borders between order, risk and execution (`.importlinter`)

Direct imports today, function-level ones included:

| From | To order | To risk | To execution | Through gateway |
|---|---|---|---|---|
| order | - | none | none | `dedup`, `exposure`, `channel` |
| risk | none | - | none | `dedup`, `channel` |
| execution | `gateway.py` | `router.py` (admission), `reconciliation.py` (storm_guard, manual_latches) | - | none |
| strategy, strategies | none | none | none | none |
| recorder | none | none | none | none |

- **Now:** five more contracts keep exactly this picture; nothing was loosened. Each name says why and what to do. Adding one forbidden import per contract broke that contract and no other.
- **Left open:** order and risk still meet through `gateway`, which imports both. Splitting that is a design change in trading code, not done here.
- **Undo:** `git checkout 328db1d8d -- .importlinter`.

### 11. `CLAUDE.md`: what "annotation" meant

The line now says that `# noqa` and `# type: ignore` must not silence a check, and that an unavoidable one needs its reason, which
is what `make suppressions-check` already enforces for `src`. No check became stricter.

For the owner to decide, markers today:

| Place | Markers | Without a reason |
|---|---|---|
| `src` | 547 | 388 |
| `scripts` | 70 | 53 |
| `tests` | 571 | 440 |
| `research` | 85 | 58 |

| Option | What changes | Effect |
|---|---|---|
| a. As now | new ones without a reason fail, `src` only | none |
| b. Remove the dead ones | `ruff check --select RUF100 --fix` on `src`, `tests`, `scripts`: 618 markers, 465 of them in `src`, silence rules that are not switched on | comments only, large diff, conflicts with open branches |
| c. After b, forbid any new marker | raise `check_suppressions.py` to count all markers, and cover `tests` | about 80 `type: ignore` in `src` stay on the list; a test that passes a wrong type on purpose needs `cast` |

Recommended: b, at a moment with few open branches, then c.

## C. Seeing the program run

None of the three is shown to help an agent yet. That needs the paid rerun; a tool that does not help there goes.

### 12. Feature map (`docs/feature-map.md`)

- **Was:** entries, tests and metrics of a stage were spread over `docs/architecture/pipeline-chains.md` and 30 module pages.
- **Now:** one page, six stages: entry, tests to run first, how to look. `make agent-docs-check` (part of `make check` and CI)
  fails when a path is gone, and when a class, method or metric named on the page is no longer defined in its file.
  `AGENTS.md` does not mention it.
- **Undo:** `git rm -r docs/feature-map.md docs/agent-harness/candidate-skills`. The candidate steps name the page, so they go with it.
- **Talk:** a map, not a manual; a feature map the agent can start from.

### 13. `make replay` (`scripts/replay_orders.py`)

- **What existed:** `hft run --mode replay` compares intents with recorded live ones and stops before risk; `shadow_runner` turns
  intents into commands and stops there; `test_risk_order_execution_pipeline.py` wires risk, order and fill for one hand-made
  order. None shows an order from creation to end, so this command uses the wiring of that test with recorded quotes.
- **Now:** ten recorded minutes in 4.6 s (100 orders), the same bytes on every run. Each order prints as strategy, risk, broker,
  cancel or fill, position. The real strategy runner, risk engine, order adapter, router and position store run; time is the
  time of the recording; the broker is a class in the script, so nothing can log in or be sent.
- **Data:** recordings under `research/data/raw`. Anything from 2026-11-06 13:45 on is refused, by the date asked for and by the
  rows in the file; a folder named sealed is refused.
- **Limits:** the fill rule is simple (price reached), so it says nothing about profit. Gateway, StormGuard's feed watch,
  reconciliation and recorder do not run.
- **Undo:** `git rm scripts/replay_orders.py tests/unit/test_replay_orders.py`, remove the `replay` target from the `Makefile` and the
  `[[deferred]]` entry for its test from `scripts/critical_tests.toml`.
- **Talk:** give the agent a way to run the thing and look.

### 14. Bug-fix steps (`docs/agent-harness/candidate-skills/fix-bug/SKILL.md`)

- **Why:** in the studied fixes the common miss was the same fault in a sibling place. The steps are: the broken rule, every caller,
  writer and exit in a table, a failing test per broken row, the fix, the table again, output pasted.
- **Not active:** the repository allows a project skill only with an ablation record that kept it
  (`tests/unit/test_check_agent_docs_absent_text.py`). The file therefore sits outside `.agent/skills` until the rerun.
- **To try it in one checkout** (not committed; `make harness-check` fails there while it is installed):

      mkdir -p .agent/skills .agents
      cp -r docs/agent-harness/candidate-skills/fix-bug .agent/skills/
      ln -s ../.agent/skills .claude/skills
      ln -s ../.agent/skills .agents/skills

- **Undo there:** `rm .claude/skills .agents/skills && rm -r .agent/skills/fix-bug`.
- **Talk:** correct once, then write it down where it is loaded only when needed.

## Whole unit suite at the end

Another job was using the machine during these runs.

| Version | Passed | Failed | Time |
|---|---|---|---|
| this branch, 3 runs | 27,792 each | 1 each, a different one each time | 220, 222, 223 s |
| `328db1d8d` (before), 1 run, new checkout | 27,695 | 2 | 634 s |

Failures here: `test_phantom_bound_to_late_trade`, `test_wal_timer_guard`, `test_ft_md_sharded_tap_seq[4]`. Before:
`test_ft_md_sharded_tap_seq[4]` and `test_feed_adapter_base` (stall callback). All wait for a thread or a timer within a fixed time.
The first two were not seen failing on the old version in its single run; neither they nor `src/` were changed here, and the first
passed 10 of 10 times alone, 5 of them with the CPU overloaded.

## Did this branch break two timing tests?

Written before the runs. `test_a_late_trade_is_bound_tracked_and_cancelled` (phantom) and
`test_a_thread_other_than_the_timer_sleeps_for_real` (wal timer) each failed once in the three runs above. Those runs are not counted here.

- **Versions:** old = `328db1d8d`, new = the commit before this section. Each has its own detached worktree and environment.
- **Order:** old, new, old, new, one at a time. First one uncounted run of `tests/unit/hotpath` on each side, so that neither compiles kernels.
- **Part 1:** the whole unit suite, 5 times per side: `pytest tests/unit -q --tb=short -n auto --dist worksteal`.
- **Part 2:** the same command 5 times per side, with 12 copies of each of the two tests spread evenly over the suite: 60 per test
  and side. A small plugin, the same for both sides, adds the copies. It also notes every moment a test process stands still for
  over 1 second, with its CPU time and its stacks.
- **Noted for each run:** time, load at start and end, every failed test. No run is added, repeated or left out after seeing results.
  A run that does not finish is listed as such.
- **Reading, per test, part 2 (60 against 60):**
  - The old version fails at least once in part 1 or 2: the weakness was there before.
  - Two-sided Fisher test below 0.05 with more failures on the new side: the branch makes it worse. Fix the branch.
  - No failure on the old side and no such difference: not decided by counting. At 0 of 60 the true rate can still be 5%.
  - Independently of the counts: a stall whose stack lies in code of this branch is the branch's fault. Fix the branch.
  - Copies in one run share its load, so they are not fully independent and the Fisher test is somewhat too confident.

**Change to the plan, written before part 2 was run again.** The first five runs of part 2 (runs 1 and 2 on both sides, run 3 on the old
side) are void: they produced no test results on either side. The plugin noted stalls with `faulthandler.dump_traceback_later`, which
walks the Python stacks from a thread that does not hold the interpreter lock, and that crashed the test processes (signal 11, stack
files cut off mid-line). On a set of 8,255 tests the old plugin crashed processes 41 and 33 times in two runs and both hung; the new one
crashed none in two runs and all tests passed. The new plugin holds the lock and notes the main thread's stack just *after* a stall, so
it shows what followed the stall rather than its middle. Part 2 starts again from run 1: 5 runs per side, 60 copies per test and side,
old and new in turn. After each run the exit code, the number of tests and the 12 copies are checked, and a bad run stops everything.
Part 1 and the rules for reading are unchanged.

### Result

**Stopped early, after seeing results.** Part 2 ended with 3 of the planned 5 runs per side: the fourth run on the old side hung (over
15 minutes at about 7% CPU, normally under 6), and the question had cost more time than it is worth. The cause of the hang was not looked for.
The five void runs with the old plugin and the hung run are not counted.

| Test | Old: failed / tries | New: failed / tries |
|---|---|---|
| `test_a_late_trade_is_bound_tracked_and_cancelled` | 0 / 41 | 0 / 41 |
| `test_a_thread_other_than_the_timer_sleeps_for_real` | 0 / 41 | 0 / 41 |

41 = 5 whole runs in part 1 and 3 runs with 12 copies in part 2. **Not decided by counting:** nothing here says that the branch broke these
tests, and a rare failure is not excluded; a true rate of up to about 7% can show 0 of 41. Each failed once in the three runs before
this comparison, all on the new side, so the weakness is real, but whether the old version has it was not seen.

What the code says: both tests fail only when a whole test process stands still, for 2 seconds (timer) or about 5 (phantom). The branch
adds no thread to the test processes. The plugin noted 4 stalls in the six complete runs, all 1.0 to 1.3 seconds: 2 on the new
side while pytest was closing, 2 on the old side around `test_background_tasks_retained.py`. None was in code of this branch.

Other failures in the 8 complete runs per side:

| Test | Old | New |
|---|---|---|
| `test_ft_md_sharded_tap_seq.py::test_committed_events_carry_the_tap_sequence_in_per_symbol_order[4]` | 2 | 3 |
| `test_unit01_fault_detector.py::test_benchmark_smoke_detects_every_injected_fault` | 2 | 0 |
| `test_unit09_corrupt_replay.py::test_wal_batch_split_headers_count_each_section` | 0 | 1 |

The last one was seen on the new side only, once; its cause was not looked for.

Whole suite, same machine load, sides in turn, in seconds with start-up:

| | Old | New |
|---|---|---|
| Part 1 | 375, 357, 347, 318, 403 (mean 360) | 301, 267, 251, 284, 306 (mean 282) |
| Part 2 | 328, 356, 335 (mean 340) | 256, 265, 267 (mean 263) |

So the branch saves about 22% of the whole suite under the same load. The 220 to 223 seconds above are pytest's own count on another
occasion and must not be set against these.
