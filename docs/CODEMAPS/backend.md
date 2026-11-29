<!-- Generated: 2026-03-30 | Counts recounted: 2026-11-29 (origin/main 24dea4b1d) | Files scanned: 407 | Token estimate: ~950 -->

# Backend Codemap

## Service Graph (bootstrap.py → system.py)

```
SystemBootstrapper.build()
  ├─ Queues: raw(65536), raw_exec(8192), risk(4096), order(2048), recorder(16384)
  ├─ RingBufferBus
  ├─ MarketDataService ← raw_queue consumer, bus+recorder publisher
  ├─ FeatureEngine (v3, 27 features) ← LOBEngine output, FeatureUpdateEvent publisher
  ├─ StrategyRunner ← bus consumer → OrderIntent → risk_queue
  ├─ RiskEngine|GatewayService ← risk_queue → OrderCommand → order_queue
  ├─ OrderAdapter ← order_queue → broker API
  ├─ ExecutionRouter ← raw_exec_queue → fills/positions → bus
  ├─ ReconciliationService ← bus consumer (fill reconciliation)
  ├─ RecorderService ← recorder_queue → ClickHouse/WAL
  └─ Optional: SessionGovernor, AutonomyMonitor, CheckpointService
```

## Module Map (src/hft_platform/)

### Hot Path (latency-critical)

| Module | Files | LOC | Key Classes | Responsibility |
|--------|-------|-----|-------------|----------------|
| feed_adapter/ | 52 | 21,033 | BrokerClientProtocol, Normalizer, LOBEngine | Multi-broker ingestion, normalize, LOB |
| feed_adapter/shioaji/ | 28 | 13,811 | ShioajiClientFacade, QuoteRuntime, TickDispatcher, ReconnectOrchestrator | Shioaji broker integration |
| feed_adapter/fubon/ | 14 | 4,433 | FubonClientFacade, QuoteRuntime | Fubon broker integration |
| engine/ | 3 | 1,066 | RingBufferBus | Lock-free event routing |
| feature/ | 8 | 2,416 | FeatureEngine, FeatureRegistry | 27 LOB-derived features (v3) |
| strategy/ | 5 | 2,579 | StrategyRunner, BaseStrategy, StrategyContext | Strategy SDK + dispatch |
| risk/ | 15 | 6,136 | RiskEngine, StormGuard | Risk validation + HALT FSM |
| order/ | 8 | 7,302 | OrderAdapter, CircuitBreaker | Broker dispatch + rate limits |
| execution/ | 11 | 5,892 | ExecutionRouter, PositionStore | Fill routing, position O(1) |

### Infrastructure

| Module | Files | LOC | Key Classes | Responsibility |
|--------|-------|-----|-------------|----------------|
| services/ | 16 | 11,752 | HFTSystem, SystemBootstrapper, MarketDataService | Lifecycle + orchestration |
| config/ | 13 | 3,477 | load_settings(), build_symbols() | Layered config merge |
| core/ | 11 | 1,809 | InstrumentRegistry, RateLimiter, Timebase | Shared primitives |
| recorder/ | 21 | 8,262 | RecorderService, WALWriter, DataWriter | ClickHouse + WAL persistence |
| observability/ | 8 | 3,223 | MetricsRegistry, LatencyRecorder | Prometheus metrics |
| gateway/ | 7 | 2,163 | GatewayService, ExposureStore | CE-M2 order gateway (opt-in) |
| notifications/ | 10 | 2,648 | TelegramSender, AlertmanagerBridge, NotificationDispatcher | Multi-channel alerts |

### Application

| Module | Files | LOC | Key Classes | Responsibility |
|--------|-------|-----|-------------|----------------|
| strategies/ | 18 | 4,516 | CascadeBounce, OpportunisticMM, SimpleMM | Strategy implementations |
| alpha/ | 57 | 15,539 | run_alpha_validation(), promote_alpha(), CanaryMonitor | Alpha governance (Gate A-E) |
| reports/ | 17 | 5,104 | FactExtractor, Reasoner, Composer, Distributor | Three-layer market analysis |
| monitor/ | 19 | 5,706 | MonitorEngine, Renderer | Live TUI monitoring |
| bot/ | 5 | 1,015 | create_app(), schedule_jobs() | Interactive Telegram bot |
| backtest/ | 13 | 2,609 | HftBacktestAdapter, HftBacktestRunner | Research backtest integration |
| cli/ | 16 | 3,728 | main(), cmd_run, cmd_alpha | CLI entry point |
| ops/ | 26 | 6,187 | BackupManager | Ops tooling |

## Strategy Implementations

| Strategy | File | Purpose | Status |
|----------|------|---------|--------|
| SimpleMM | simple_mm.py | Basic market-making | Active |
| OpportunisticMM | opportunistic_mm.py | Reactive MM with spread gate + toxicity filter | Shadow |
| CascadeBounce | cascade_bounce.py | Contrarian bounce after cascade move | Shadow (TMF) |
| MMHawkes | mm_hawkes.py | Hawkes-process market-making | Research |

The Rust-backed alpha strategy was removed together with Rust on 2026-11-23.

## Feature Engine v3 (27 features)

```
v1 [0-15]:  best_bid, best_ask, mid_price_x2, spread_scaled, bid/ask_depth,
            depth_imbalance_ppm, microprice_x2, l1_bid/ask_qty, l1_imbalance_ppm,
            ofi_l1_raw/cum/ema8, spread_ema8_scaled, depth_imbalance_ema8_ppm

v2 [16-21]: ofi_depth_norm_ppm, ret_autocov_5s_x1e6, tob_survival_ms,
            impact_surprise_x1000, deep_depth_momentum_x1000, toxicity_ema50_x1000

v3 [22-26]: ofi_l1_ema5s, ofi_l1_ema30s, imbalance_ema5s_ppm,
            spread_ema30s, spread_ema300s
```

## Reports Pipeline (NEW three-layer architecture)

```
DataCollector → FactExtractor (6 extractors)
  → Reasoner (bias, levels, scenarios, narrative)
    → Composer (tier-aware MessageParts)
      → Distributor (Telegram, file)
```

## Queue Overflow Policy

| Queue | Size | Overflow Action |
|-------|------|-----------------|
| raw_queue | 65536 | Drop + degrade mode |
| raw_exec_queue | 8192 | Overflow ring buffer (4096) → 3+ overflows = HALT |
| risk_queue | 4096 | Backpressure |
| order_queue | 2048 | Backpressure |
| recorder_queue | 16384 | Drop + degraded mode (never block hot path) |