# Modules Reference (Consolidated)

> **For code-level gotchas and patterns**, see `.agent/memory/module_gotchas.md`.
> **For canonical architecture**, see `docs/architecture/current-architecture.md`.
> **Rust**: the project-owned Rust extension (`rust_core/`, PyO3) was removed on 2026-11-23. Every module below runs on Python only.

This document is a compressed directory map of `src/hft_platform/` (35 top-level directories, 40 directories with Python code incl. nested, 403 Python files; the counting method is under Summary Statistics).

<!-- Directory map from codebase scan 2026-04-01; counts re-verified 2026-10-16; col2 class and file identifiers re-verified against src/hft_platform/ source on 2026-11-29 (names that no longer exist were removed or corrected to the real name; manual doc — no generator script). Responsibility prose beyond identifiers not re-verified. -->

## Hot Path Modules (Latency-Critical)

These modules run the primary event loop. Any changes here must adhere strictly to the **Precision Law** (no floats for prices) and **Allocator Law** (no heap allocations per tick).

| Subpackage | Key Classes / Files | Responsibility |
|---|---|---|
| **feed_adapter/** | `MarketDataNormalizer` (45KB), `LOBEngine` (27KB), `broker_registry`, `protocol` | Multi-broker ingestion via registry pattern (`HFT_BROKER`). Normalizes to `TickEvent`/`BidAskEvent`. Maintains per-symbol LOB state. Emits `LOBStatsEvent`. |
| **feed_adapter/_base/** | `BaseBrokerSessionRuntime`, `BaseQuoteWatchdog`, `CooldownManager` | Shared broker abstractions: login retry + exponential backoff, feed stall watchdog, subscription cooldown. |
| **feed_adapter/shioaji/** | `ShioajiClientFacade`, `ShioajiClient` (44KB), `TickDispatcher`, `ReconnectOrchestrator` + 16 more | **26 files.** Full Shioaji sub-package: session/quote/order/account/contracts runtimes, tick dispatch (async worker thread), reconnect orchestration, multi-client routing, WebSocket connection pool. |
| **feed_adapter/fubon/** | `FubonClientFacade`, `FubonQuoteRuntime` + 12 more | **14 files.** Fubon sub-package (same structure as Shioaji). Pre-allocated translation buffers, 10s cooldown. |
| **feature/** | `FeatureEngine` (38KB), `FeatureRegistry` | 27 LOB-derived features (v3: stateless + rolling + depth/toxicity + multi-window EMA). Default: `lob_shared_v3`. Python feature kernel. `HFT_FEATURE_ENGINE_ENABLED=1`. |
| **engine/** | `RingBufferBus` | Python ring buffer pub/sub. Routes events to StrategyRunner. |
| **strategy/** | `StrategyRunner`, `BaseStrategy`, `StrategyContext`, `StrategyRegistry` | Consumes bus events, dispatches to strategies, collects `OrderIntent`. Per-strategy circuit breaker. Budget timeout. Feature compat checking. |
| **risk/** | `RiskEngine` (25KB), `StormGuard`, 5 validators, `FastGate`, `GreeksLimitValidator`, `LiquidityGate` | **15 files.** Synchronous validation chain (PriceBand, MaxNotional, PositionLimit, DailyLoss, Greeks). StormGuard FSM (NORMAL→WARN→HALT). Hot-reload via SIGHUP. |
| **order/** | `OrderAdapter` (53KB), `CircuitBreaker`, `DeadLetterQueue`, `halt_canceller.py` (`cancel_all_live_orders`), `ShadowOrderSink` | **8 files.** Order dispatch + lifecycle: rate limiting (180/250 per 10s), 5ms coalescing, per-strategy circuit breaker, shadow mode, DLQ (TTL 30s). |
| **execution/** | `ExecutionRouter`, `PositionStore`, `ExecutionNormalizer`, `TriggerExecutor` | **11 files.** Fill normalization, integer-only position tracking, startup/EOD reconciliation, checkpoint, strategy-side price-triggered order helper, MTM, fill DLQ. |
| **gateway/** | `GatewayService`, `ExposureStore`, `IdempotencyStore`, `GatewayPolicy`, `FileLeaderLease` | **7 files.** CE-M2 optional gateway: 7-step synchronous dispatch (dedup, policy, exposure, risk, command, dispatch, commit). Bounded 10K entries with eviction. `HFT_GATEWAY_ENABLED=0` (default off). |

## Data & Event Models (Contracts)

| Subpackage | Key Classes / Files | Responsibility |
|---|---|---|
| **events.py** | `TickEvent`, `BidAskEvent`, `LOBStatsEvent`, `FeatureUpdateEvent`, `BookStats`, `FusedBookStats` | Canonical event types on the EventBus. All prices **scaled `int` (x10000)**. |
| **contracts/** | `OrderIntent`, `OrderCommand`, `RiskDecision`, `FillEvent`, `PositionDelta`, `OrderEvent` | Inter-module boundaries (strategy to risk to execution). `types.py`: `Side`, shared enums. |
| **trade_classifier.py** | `TradeClassifier` | EMO trade classification: AT_QUOTE(1000), INSIDE(800), TICK_RULE(500). |

## Infrastructure & Control Plane

| Subpackage | Key Classes / Files | Responsibility |
|---|---|---|
| **services/** | `HFTSystem`, `SystemBootstrapper`, `MarketDataService` (5 mixins), `ServiceRegistry`, `heartbeat.py` | **16 files.** App lifecycle: builds 5 bounded queues + 18 services. Supervision loop (lag/depth/liveness). SIGTERM/SIGINT handler. |
| **config/** | `loader.py`, `schema.py`, `symbols.py`, `wizard.py` | **13 files.** 5-layer config merge (Base YAML, Env YAML, settings.py, ENV, CLI). msgspec validation. Symbol DSL. |
| **core/** | `timebase`, `pricing.PriceCodec`, `order_ids`, `instrument_registry`, `market_calendar`, `rate_limiter`, `session_hooks` | **11 files.** `now_ns()` (mandatory). PriceCodec (x10000 scaled int). Trading calendar. Rate limiter. |
| **recorder/** | `RecorderService`, `Batcher`, `DataWriter`, `WALWriter`, `WALLoaderService`, `DiskPressureMonitor` | **22 files.** Durable storage: columnar double-buffer batching, ClickHouse insert + WAL fallback, WAL-first mode (CE-M3), WAL replay with dedup/DLQ, disk pressure monitor, shard claim. |
| **migrations/** | `clickhouse/*.sql` (27 files, 1185 lines) | ClickHouse DDL management. Tables: market_data (6mo TTL), orders/fills (1yr), audit (2yr). Auto-applied on boot. |
| **observability/** | `MetricsRegistry` (100+ metrics), `HealthServer`, `LatencyRecorder` | **8 files.** Prometheus metrics. HTTP health endpoints (`/healthz`, `/readyz`, `/status`). Pipeline latency tracking. |
| **notifications/** | `NotificationDispatcher`, `TelegramSender`, `WebhookSender`, `AlertmanagerBridge` | **10 files.** Critical (HALT, daily loss) + normal event routing. Telegram/Webhook/AlertManager. |
| **ipc/** | `ShmSnapshotWriter`, `ShmSnapshotReader` | Shared memory snapshot for inter-process state sharing. |

## Operations Plane

| Subpackage | Key Classes / Files | Responsibility |
|---|---|---|
| **ops/** | `SessionGovernor`, `TrackGate`, `AutonomyMonitor`, `PositionFlattener`, `MarginMonitor`, `BackupManager` | **26 files.** Session phase FSM (INIT to CLOSED). Autonomy degradation (NORMAL to HALT). Emergency flattening. Margin monitoring. Config snapshot. Daily PnL report. Manual rearm. |

## Application Layer

| Subpackage | Key Classes / Files | Responsibility |
|---|---|---|
| **cli/** | 11 subcommand modules (plus the `_parser` and `_utils` helpers): `_run`, `_alpha`, `_feature`, `_health`, `_ops`, `_risk`, `_symbols`, `_tca`, `_checks`, `_feasibility`, `_golive` | CLI entry point (`hft`). Commands: run, init, check, wizard, alpha, feature, config, backtest, recorder, diag, feed. |
| **strategies/** | `simple_mm`, `mm_hawkes`, `cascade_bounce`, `opportunistic_mm` | Plus 5 alpha strategies in `alpha/` subdir: `alpha_ofi`, `alpha_hawkes`, `alpha_deep_hawkes`, `alpha_mhp`, `alpha_propagator`. |
| **alpha/** | `validation.py` (57KB), `promotion.py` (39KB), `canary.py`, `experiments.py`, `pool.py`, `paper_trade_batch.py`, `latency_audit.py`, `screener.py`, `audit.py` | **54 files.** 6-gate alpha governance: Gate A (data), B (statistical), C (backtest), D (quant threshold), E (paper-trade), F (retired Rust-readiness gate: skipped and passing unless `enable_rust_readiness_gate` is set; when set, NOT_APPLICABLE if the validation profile declares `gate_f`, otherwise it fails with `project_rust_support_removed`). |
| **backtest/** | `HftBacktestRunner`, `HftBacktestAdapter`, `EquitySeries` | **13 files.** HftBacktest integration: JSONL to NPZ convert, feed/elapse loops, equity tracking, scorecard reporting. |
| **monitor/** | `MonitorEngine`, `_renderer.py`, `_tui.py`, `CHPoller`, `RedisPoller` | **19 files.** Live signal monitoring TUI. Dual data: ClickHouse (historical) + Redis (live). Panels: portfolio, PnL, orders, positions, health. |
| **bot/** | `app.py`, `handlers.py`, `scheduler.py` | Telegram Bot: interactive commands, scheduled reports. |
| **reports/** | `pipeline.py` (`build_report`, `HybridReportResult`), `DataCollector`, `ReportComposer`, `Distributor`, `facts.py`, `LLMReportReasoner`, `BiasReasoner`, `LevelReasoner`, `ScenarioReasoner`, `NarrativeReasoner` | **17 files.** Daily market report pipeline: collect, extract facts, reason, compose, distribute. Rules: `informed_flow`, `support_resistance`. |
| **tca/** | `TCAAnalyzer`, `SlippageDecomposer`, `FeeCalculator`, `SlippageBreakdown` | **6 files.** Transaction Cost Analysis: decision-vs-fill slippage, maker/taker fees, reporting. |
| **options/** | `black76_price`, `solve_iv` (pricing.py), `compute_greeks`, `portfolio_greeks`, `GreeksResult`, `PositionGreeks`, `AggregatedGreeks` (greeks.py), `VolSurface` (surface.py) | **4 files.** Black-76 pricing and implied vol, closed-form Greeks, IV surface. Offline float analytics; see `docs/modules/options.md`. |
| **analytics/** | `queries.py` | Pre-built ClickHouse analytical queries. |
| **diagnostics/** | `replay.py`, `trace.py` | Event replay for post-mortem, decision trace sampling. |
| **testing/** | `SyntheticTickGenerator` (load_generator.py), `RecordingOrderAdapter`, `ShadowResult`, `run` (shadow_runner.py) | Load generation and shadow execution. Ships inside the package (`pyproject.toml` packages `src/hft_platform`); imported only by tests and by `testing/__main__.py`. There is no fault injector. |
| **utils/** | `logging.py`, `serialization.py` | structlog setup, JSON/orjson serialization helpers. |
| **scripts/** | 7 operational scripts | Synthetic data generation, latency monitoring, futures subscription. |

<!-- END AUTO-GENERATED -->

## Summary Statistics

| Metric | Count |
|--------|-------|
| Top-level directories under `src/hft_platform/` | 35 (33 hold Python code; `migrations/` is SQL only; `healing/` has no `.py`; 9 have no `__init__.py`) |
| Directories with Python code, incl. nested | 40 |
| Python files | 403 |
| Makefile targets | 159 |
| ClickHouse migrations | 27 files, 1185 lines |
| ClickHouse tables (`CREATE TABLE` targets) | 30 (includes the transient `hft.fills_new` of a table rebuild) |
| Prometheus metrics | 276 |
| `HFT_*` string literals in `src/` | 588 (an upper bound on environment variables read) |

Counted on `origin/main` at 2026-10-16. Methods, so the next refresh gets the same answer:

- Python files: `find src/hft_platform -name '*.py' -not -path '*/__pycache__/*' | wc -l`.
- Directories: immediate subdirectories of `src/hft_platform/` except `__pycache__`; "with Python code" is every
  directory below the root that holds at least one `.py` file.
- Makefile targets: lines of the form `name:` at the start of a line in `Makefile`, excluding `.PHONY` and `:=`
  assignments.
- ClickHouse tables: distinct names after `CREATE TABLE [IF NOT EXISTS]` across `migrations/clickhouse/*.sql`
  (two materialized views are separate).
- Prometheus metrics: distinct `Counter`/`Gauge`/`Histogram`/`Summary` definitions whose first argument is
  `_pn("...")` in `observability/metrics.py`.
- `HFT_*` literals: distinct quoted `"HFT_..."` strings in `src/hft_platform/**/*.py`; it includes names that are
  not environment variables, so read it as a ceiling. `docs/operations/env-vars-reference.md` is the list that
  matters.