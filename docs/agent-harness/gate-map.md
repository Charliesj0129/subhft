# Existing gates and the error classes they cover

Part of the [agent harness](README.md): the result of task T20 in [stage 0](stages/stage-0.md), read from the code at `bedcf5beb` on 2026-12-26. The classes are those of [determinism.md](design/determinism.md).

**Status:** draft for the owner's review of the gaps. The code was read, not run; a sample of the rows was checked a second time. A gate covers a class only when its code rejects an instance of it.

## Findings

- Five of the eight classes have no control. The other three have a partial one.
- Most gates guard something else: import borders, precision, test hygiene, documents, performance. They are marked for review below, which does not mean that they are useless.
- `scripts/check_discipline.py --ci` scans `src/` only (`scripts/check_discipline.py:1666`), so `scripts/` and `research/` are outside every HFT rule.
- Most recorded incidents fit none of the eight classes ([incident-classes.md](incident-classes.md)).

## Classes

| Class | Strongest control today | Kind | What still passes |
|---|---|---|---|
| A shared resource replaced by a private copy | none | | `PositionStore` builds its own `SymbolMetadata` (`src/hft_platform/execution/positions.py:163`), and so does the execution normalizer (`src/hft_platform/execution/normalizer.py:57`) |
| A default where data is missing | none; some code logs a warning and returns the default (`src/hft_platform/tca/fee_calculator.py:119`) | | point value 1 for an unknown symbol (`src/hft_platform/feed_adapter/normalizer.py:400`) |
| A failure counted as success | partial: HFT-D004, no new silent `except` in `src/` (`scripts/check_discipline.py:1561`), held down by `scripts/check_ratchet_baselines.py` | static rule | `scripts/daily_reconcile.py` logs a broker error and returns an empty result (`scripts/daily_reconcile.py:273`), then counts empty on all sides as a match (`scripts/daily_reconcile.py:69`) |
| One concept, several definitions | none | | every weekday is a trading day when no calendar is loaded (`src/hft_platform/core/market_calendar.py:221`); eight files in `src/` call `weekday()` |
| Two wirings | none | | `scripts/replay_orders.py` builds the components itself (`scripts/replay_orders.py:281`) |
| A wrong unit or multiple | partial: the daily-loss threshold tests (`tests/unit/test_daily_loss_scale_and_halt_latch.py:138`) | test | the same double division in a risk check that no test drives; the `NewType` aliases (`src/hft_platform/contracts/types.py:12`) do not stop arithmetic between units |
| An identifier that is not unique | partial: the fill-dedup tests (`tests/unit/test_fill_dedup_reissued_seqno.py:190`) | test | partial fills of one order with the same price and time (`src/hft_platform/execution/router.py:68`) |
| Research and live are different code | none | | formulas of `research/candidate_loop/` and bar-study strategy files are not compared with `src/hft_platform/strategies/` |

## Gates

"Blocks" means that a finding fails CI. "Review" marks a gate that covers none of the eight classes.

| Gate | Rejects | Blocks | Class |
|---|---|---|---|
| `discipline`, `discipline-hft` | the HFT rules below | yes, for the blocking rules | failure counted as success, partial |
| `ratchet-baselines-check` | a rise in the suppression, comment or silent-except baseline | yes | failure counted as success, indirect |
| `arch-gate` (`scripts/arch_conformance_gate.py`) | broker imports outside the adapters, dataclasses without slots, `datetime.now()` | yes | review |
| `dependency-boundary` (`.importlinter`; not in `scripts/gates.toml`) | imports across the layer borders | yes | review |
| `float-gate` (`scripts/check_float_in_financial_paths.py`) | floats in order, risk, execution and the normalizer | yes | review: precision, not units |
| `canary-evaluate` (`scripts/code_canary_gate.py`) | metrics after a deploy worse than the baseline | no, run by the operator | review |
| `research-fills-check` | midpoint fills and uncapped fill estimates in research | yes | review |
| `research-check` | lint bug classes and the research coverage floor | yes | review |
| `hotpath-profile-check` | hot-path profiles that cannot pair the R47 lockstep | yes | review |
| `p0-evidence-check` | P0 evidence that does not match its inventory | yes | review |
| `p0-completion-check` | an incomplete P0 milestone | no | review |
| `coverage-domain`, `critical-tests-check` | coverage below the floor per package; money-safety tests that are neither critical nor deferred | yes | review |
| `test-assertion-check`, `test-collection-check`, `test-name-check`, `test-quality-pattern-check` | tests without assertions, that cannot be collected, badly named or tautological | yes | review |
| `agent-docs-check`, `harness-check`, `env-vars-guard`, `ci-parity-check`, `workflow-pipefail-check` | documents, variables and CI steps out of step with the tree | yes | review |
| `suppressions-check`, `comment-ratchet-check` | new suppressions without a reason, new comment lines | yes | review |
| `benchmark-darwin-gate` | benchmark regressions | yes | review |
| `dead-config-scan`, `dead-metrics-scan`, `docs-contract-check` | nothing: they report | no, warning only | review |
| `commit-msg-check` | malformed commit messages | no, runs at commit | review |
| `callback-latency-report`, `feature-canary-report`, `ch-query-guard-check`, `deploy-drift-check`, `release-channel-gate` | operator checks on a running system | no | review |
| `broad-except-audit` | nothing: it reports | no | review |

## HFT rules

Blocking rules are listed at `scripts/check_discipline.py:1612`.

| Rule | Rejects | Blocks | Class |
|---|---|---|---|
| D004 | a new silent `except` above the file's baseline | yes | failure counted as success, partial |
| D001, D003 | a dropped error; a broad `except` that does not raise again | only through D004 | failure counted as success, partial |
| A001 to A004 | imports across the broker, contract and event borders | yes | review |
| P001, P002, P003, P005 | wall clock, pandas, blocking HTTP and `Decimal` on the hot path | yes | review |
| P004 | a float annotation on a money field | yes | review |
| O001, T001 | module-level metric collectors; thread loops without a guard | yes | review |
| D002, S001 | test detection in production code; very long files | no, warning only | review |

The hooks in `.claude/hooks/` add no class: `red_line_guard.py` and `scope_guard.py` block commands and edits, and the others repeat the checks above as feedback.
