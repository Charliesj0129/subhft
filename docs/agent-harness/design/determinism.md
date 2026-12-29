# Deterministic engineering and architecture tests

Part of the [agent harness design](../README.md), which explains the marks (Fact, Earlier analysis, Talk, Inference, Proposal).

## Why this belongs to the harness

- The judge decides by rerunning. When the same input gives different results, the judge can only guess. A false red teaches agents to ignore red; a false green is worse. Earlier analysis: 60 of 74 nightly runs were red, 45 of them not for a product reason; noise from `os.fsync` broke 9 test functions in 6 files; 4 drill logs counted as passed although the ClickHouse login had failed.
- Architecture tests make a whole class of error impossible to write, or certain to be caught. Earlier analysis: 25 to 26 of 43 past cases (33 of them fixes) missed the same fault in a sibling place; 15 of 26 later defects were of a kind seen before, and the old checks caught 2 of those 15.

## Determinism: the same input always gives the same result

| Source | Rule |
|---|---|
| Time | read only through an injected clock; trading day, session and day roll come from one calendar module |
| Randomness | seeds are injected from outside and recorded |
| Order | replay advances in the recorded event order; tests whose result depends on scheduling order are registered |
| External resources | tests use stand-ins with recorded behaviour; tests that need a real resource run in their own CI job, and an unreachable resource is an environment red, never a pass |
| Inputs | every run records hashes of its inputs: code version, configuration, symbol file, data version, package versions; the judge accepts no run without them |

- **Live must be replayable,** so live inputs and decisions are recorded completely. Fact: the intent recorder is off unless `HFT_INTENT_RECORDER_ENABLED` is set (`src/hft_platform/recorder/worker.py:764`), and the daily replay diff reports strategies that need a context as `strategy_unbuildable` (`src/hft_platform/replay/cli_runner.py:124`), so they are not compared.
- **Nothing compared means unverified, not passed,** in tests, replay and reconciliation alike.
- **Run twice:** the judge runs tests and replays twice, with another seed or order. A difference is instability: it is fixed, or registered and quarantined, and the conditions a quarantined test covers are unverified.

## Error classes from the defect history

| Class | Example (fact) | Strongest workable control |
|---|---|---|
| A shared resource replaced by a private copy | `SymbolMetadata(` is called at 10 construction sites in `src`; `PositionStore` builds its own (`src/hft_platform/execution/positions.py:163`, present since at least commit 7a4b93ac2 of 2025-12-15) until the wiring replaces it (`src/hft_platform/services/bootstrap.py:950`); the 2026-12-22 multiplier error is recorded at `src/hft_platform/execution/positions.py:194` | interface: built once in the startup wiring, components receive it only as a parameter |
| A default where data is missing | point value 1 for unknown symbols (`src/hft_platform/feed_adapter/normalizer.py:400`, `src/hft_platform/execution/mtm.py:88`, `src/hft_platform/tca/analyzer.py:151`); zero fee for an unknown symbol, with a warning (`src/hft_platform/tca/fee_calculator.py:119`); the first fill price as the cost when the cost is unknown at recovery (`src/hft_platform/execution/positions.py:523`); every weekday a trading day when no calendar is loaded (`src/hft_platform/core/market_calendar.py:221`) | interface: a lookup returns a value or an explicit "missing" that the caller must handle |
| A failure counted as success | `scripts/daily_reconcile.py` returns an empty result on any broker error (`scripts/daily_reconcile.py:243`) and counts empty on all sides as a match (`scripts/daily_reconcile.py:69`); the candidate loop falls back to dedupe within one batch when its query fails (`research/candidate_loop/runner.py:166`) | static rule: after catching an error, never return empty or default values; a run that compared nothing is unverified |
| One concept, several definitions | "a day" has three definitions ([Q01](../quality/Q01.md)) | one module provides it; computing it anywhere else is forbidden |
| Two wirings | `scripts/replay_orders.py` builds the components itself (`scripts/replay_orders.py:281`) | replay and tests use the production wiring |
| A wrong unit or multiple | the daily-loss validator divided by the point value a second time, so every threshold was enforced at 1/point value of its setting; seen in production on 2026-08-21 (`src/hft_platform/risk/validators.py:622`) | interface: price, quantity, point value and money are distinct types that cannot be mixed directly |
| An identifier that is not unique | fill dedup keyed on the bare seqno dropped five real fills when the paper server reissued seqnos at the day-session open (`src/hft_platform/execution/router.py:57`) | the uniqueness assumption is a test; known limits are registered, not left in comments ([Q05](../quality/Q05.md)) |
| Research and live are different code | three strategy formats: bar-study strategy files, candidate-loop formulas and the live strategy classes in `src/hft_platform/strategies/` | one strategy code; until then, replay compares the trades of both versions |

Listed earlier, with no new fact this time: threads and locks only through a framework; broker packages only in adapters; no floats for money; the order life cycle as a state machine with a single exit.

Exists today (fact); which classes these cover is not mapped yet (T20):

- `.importlinter` keeps the import borders between order, risk and execution ([layer1-loop.md](../layer1-loop.md), part 10).
- `scripts/check_float_in_financial_paths.py` (`make float-gate`) with exemptions registered in `scripts/float_gate_exemptions.yaml`; a line may instead carry an inline `# precision-ok: <reason>` (6 files in `src` do).
- `scripts/check_discipline.py` (rule HFT-D004) blocks a silent `except` when a file has more than `scripts/silent_except_baseline.json` allows. A broad `except` that logs is still allowed ([layer1-loop.md](../layer1-loop.md), part 9), so, by inference, "log and return empty" passes.
- `scripts/check_ratchet_baselines.py` keeps the entries of `scripts/ratchet_baselines.toml` from rising.
- `scripts/arch_conformance_gate.py` (`make arch-gate`).

## How rules work

- **Strength:** interface > static rule > runtime check > prose. Principles set the direction; the owner and data set the timing. Until an interface change is approved, a static rule or a runtime check holds the line.
- **A trading-code interface change needs the owner's approval with data** (decided earlier): how often the class occurred, how many places change, replay identical before and after, the historical error turning into a type error or a failing test, and the estimated cost. First candidate: shared symbol metadata as a required argument. Earlier analysis: about 18 places in product code and about 718 constructor calls in tests; not tried.
- **Block new violations first,** and clear old ones later in their own tasks; counts only fall.
- **Exceptions are registered, not left in comments:** place, reason, approver, expiry, and the condition under which the exception stops being safe, checked by a program. Fact: inline `# precision-ok` markers are accepted by the float gate; the fill-dedup limit exists only in a comment (`src/hft_platform/execution/router.py:68`); [layer1-loop.md](../layer1-loop.md) (part 11) counts 547 suppression markers in `src`, 388 of them without a reason.
- **Each rule names the historical error it exists for.** That error goes into the exam, and the rule must pass mutation tests ([outer-loop.md](outer-loop.md)).
- **Loosening a rule is judge-class.**
- **What is hard to write right is generated** from templates: a new strategy, adapter or risk check. A template change updates every generated copy, so sibling places are not missed.
- **Module notes are generated** from rules and exceptions ([memory.md](memory.md)).

## Test quality

- Every test file belongs to a CI job, checked statically. Earlier analysis: 46 test files ran in no CI job.
- Tests do not depend on real disk timing, the network or the clock; they go through injected interfaces.
- Money code is compared every night with the reference version on randomly generated fills.

## Metrics

| Metric | Counter-metric |
|---|---|
| recurrence of known classes (earlier analysis: 15 of 26) | rule false-block rate |
| sibling misses (earlier analysis: 25 to 26 of 43) | rules that never fire |
| share of red that is not a product failure (earlier analysis: 45 of 60 nightly reds) | quarantined tests and expired exceptions |
| share of runs whose two results differ | |
| violations per rule, which may only fall | |
