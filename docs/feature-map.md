# Feature map

Where each stage of the trading path starts, which tests hold it, and how to see it run.
`make agent-docs-check` fails when a path or a name behind `::` on this page no longer exists.

| Stage | Entry | Tests to run first | How to look |
|---|---|---|---|
| Market data | `src/hft_platform/services/market_data.py::MarketDataService._process_raw`: normalize, update book, publish | `tests/unit/test_market_data_service_behavior.py`, `tests/unit/test_market_data_normalizer_behavior.py`, `tests/unit/test_lob_engine_behavior.py` | `::feed_last_event_ts`, `::feed_gap_by_symbol_seconds` |
| Signal | `src/hft_platform/strategy/runner.py::StrategyRunner.process_event` calls `src/hft_platform/strategy/base.py::BaseStrategy.handle_event` | `tests/unit/test_strategy_runner_behavior.py`, `tests/unit/test_strategy_runner_staleness.py` | `make replay`; `::strategy_events_received_total`, `::strategy_intents_total` |
| Risk | `src/hft_platform/risk/engine.py::RiskEngine.evaluate`; halts: `src/hft_platform/risk/storm_guard.py::StormGuard.update` | `tests/unit/test_risk_engine_behavior.py`, `tests/unit/test_stormguard_state_machine.py`, `tests/integration/test_order_risk_halt_pipeline.py` | `make replay` (refusals with their reason); `::risk_reject_total`, `::stormguard_mode` |
| Order | `src/hft_platform/order/adapter.py::OrderAdapter.execute`, broker call in `::_dispatch_to_api`, end in `::on_terminal_state` | `tests/unit/test_order_adapter_runtime_behavior.py`, `tests/unit/test_order_adapter_execute.py` | `make replay`; `::order_actions_total`, `::order_reject_total` |
| Fill | `src/hft_platform/execution/router.py::ExecutionRouter.run`, then `src/hft_platform/execution/positions.py::PositionStore.on_fill` | `tests/unit/test_execution_router_flow.py`, `tests/integration/test_risk_order_execution_pipeline.py`, `tests/spec/test_position_conservation.py` | `make replay` (fill and position); `::execution_events_total` |
| Reconciliation | `src/hft_platform/execution/reconciliation.py::ReconciliationService.sync_portfolio` | `tests/unit/test_reconciliation_comprehensive.py`, `tests/unit/test_branch_reconciliation_sync.py` | tests only, the replay does not run it; `::reconciliation_discrepancy_count`, `::position_drift_qty` |

A name that starts with `::` belongs to the file named before it in the same cell. With no file there, it is a metric in
`src/hft_platform/observability/metrics.py`.

## Commands

- `make test-file FILE=<test>`: one file. `make test-changed`: the unit tests that import what you changed.
- `make replay`: ten recorded minutes through strategy, risk, order and fill code, each order from creation to its end.
  `make replay ARGS="--help"` for other days and one order.
- `make diff`: what changed, with the patch saved to a file.

## Twins: a rule here often lives in two places

- Brokers: `src/hft_platform/feed_adapter/shioaji` and `src/hft_platform/feed_adapter/fubon`.
- R47 in Python (`src/hft_platform/strategies/r47_maker.py`) and compiled (`src/hft_platform/hotpath`).
- Risk admission with the gateway (`src/hft_platform/gateway/service.py`) and without it (`src/hft_platform/risk/engine.py`).
- Recording to ClickHouse and to the WAL: `src/hft_platform/recorder`.

Whole flow with queues and threads: `docs/architecture/pipeline-chains.md`. Module pages: `docs/modules/README.md`.
