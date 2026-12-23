# Layer 1: the inner loop of one session (2026-12-23)

Branch `feat/layer1-loop`, from `origin/main` f485f1a00. The practices come from two talks: Lauren Tan on making mistakes
impossible to write, and the four-layer harness talk on the minimal loop. "Talk" below names the practice. Every number was
measured on this machine (20 cores, 29 GB, load 2 to 14) unless it says otherwise.

A tool that works is not yet a better agent. That needs a rerun of old tasks with a model, which has not been done.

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
- **Undo:** revert the commit. The directory can be deleted at any time.

### 2. The C YAML parser in tests (`tests/fast_yaml.py`)

- **Was:** 74% of the time of the risk tests was the Python YAML parser, reading `config/symbols.yaml` several times per engine.
- **Now:** `yaml.safe_load` uses libyaml in tests. All 157 tracked YAML files read the same, value and type; errors keep their text.
- **Undo:** remove `fast_yaml.install()` from `tests/conftest.py`.

### 3. Named files only (`tests/named_files.py`)

- **Was:** pytest listed all of `tests/unit` once per file argument: 13 s for 54 files, in every worker.
- **Now:** 1.6 s, same 960 tests.
- **Undo:** remove the two hook lines from `tests/conftest.py`.

### 4. `make test-changed` (`scripts/select_tests.py`)

Runs the unit tests that import what the branch changed, or `FILES="..."`. An earlier study measured the import match at 89%
of the test files that proved a change (25 tasks), so it does not replace the whole suite.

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

- **Why this API:** 3 of the 20 trading-code fixes in the 63 studied cases were about metrics (f3f205909, 27b79d571, 0d57b6bda), and tests are allowed ground.
- **Was:** 70 hand-written resets in 27 files, in several forms. Saving the old registry and putting it back leaves one that is not exported, and a later test in the same worker fails. One of two whole-suite runs failed this way. Running `test_module_collectors_exported.py` or `test_critical_metric_drivers.py` before the recorder test failed every time.
- **Now:** `new_metrics()`, `reset_metrics()`, `stand_in_metrics(fake)`. All tests moved, 0 bypasses left, both orders pass, and `make test-quality-pattern-check` (already in CI) rejects six forms of bypass.
- **Talk:** one entry point, then ban the way around it.
- **Undo:** revert the commit.

### 9. Rule messages that say what, why and what instead

- **Was:** most messages only named the rule, for example "pandas import on hot path (too slow)". Two pointed to things that do not exist: `BrokerProtocol` and "Law 4".
- **Now:** all 15 rule messages of `check_discipline.py` except the two that were already complete (O001, T001), and those of `check_suppressions`, `arch_conformance_gate`, `check_test_naming` and `check_test_assertions`. A test runs a violation of 13 rules and checks reason and remedy, and that the named helpers exist.
- **New ones blocked first:** an `except` that drops an error without a trace (237), or a broad one in a core module that does not even log (66), blocks when a file has more of them than `scripts/silent_except_baseline.json` allows. The 303 old ones stay as advice. A broad `except` that logs is still allowed, because rule T001 demands one in thread loops.
- **Not cleaned:** the old 303 are in trading code, so removing them can change behaviour.
- **Undo:** drop `HFT-D004` from `_BLOCKING_RULES` for the block; revert the commit for the texts.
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
- **Undo:** remove the contract blocks.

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
