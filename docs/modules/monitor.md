# monitor — Live Signal Monitoring TUI

> **Package**: `src/hft_platform/monitor/`
> **Runtime Plane**: Observability
> **Files**: 19 Python files (`__init__.py` included)

## Overview

Terminal UI for live signal monitoring. Data comes from ClickHouse (default), Redis, a shared-memory source, or a hybrid of these.

## Files

| File | Key Exports | Purpose |
|------|-------------|---------|
| `_engine.py` | `MonitorEngine` (line 52) | Data orchestration and polling |
| `_ch_poller.py` | `CHPoller` (line 51) | ClickHouse polling |
| `_redis_poller.py` | `RedisPoller` (line 20) | Redis polling |
| `_redis_wire.py` | `RedisClient` (line 48) | Redis wire client |
| `_redis_publish.py` | `MonitorLivePublisher` (line 41) | Live publisher |
| `_data_source.py` | `Poller`, `DataSource` (Protocols, 28, 56), `CHDataSource` (87), `ShmDataSource` (141), `HybridDataSource` (352), `RedisHybridSource` (490) | Data-source adapters |
| `_health_panel.py` | `HealthState` (37) | Health panel |
| `_pnl_panel.py` | `CostPanelData` (35) | PnL and cost panel data |
| `_alpha_dispatcher.py` | `AlphaDispatcher` (20) | Alpha panel dispatch |
| `_types.py` | `MonitorConfig` (97), `MonitorState`, `EventFlag`, `Severity`, `SymbolState` (218), and others | Shared types |
| `_config_loader.py` | (functions) | Config and env resolution |
| `_renderer.py`, `_tui.py`, `_detail_panel.py`, `_enrichment.py`, `_events.py`, `_session.py`, `cli.py`, `_data_source.py` | — | Rendering, panels, CLI |

There are no `MonitorRenderer` or `TUI` classes in `monitor/`. `_renderer.py` holds module-level builders (`build_header` line 70, `build_table` line 116, `build_footer` line 653, `build_help_overlay` line 706); `_tui.py` holds `run_monitor` (line 15).

## Panels

- Health: `_health_panel.py`, which includes an Orders/CB status line (line 205).
- PnL: `_pnl_panel.py`.
- Detail: `_detail_panel.py`.
- The Greeks panel from the old text is absent (grep for "Greeks" in `monitor/`: no match). See options.md.
- Portfolio and Positions panels: NOT VERIFIED.

## Data sources

| Setting | Default | Source |
|---------|---------|--------|
| `HFT_MONITOR_SOURCE` | `clickhouse` | `_config_loader.py:54` |
| `HFT_MONITOR_DATA_SOURCE` | `auto` | `_config_loader.py:89`; values `ch`, `shm`, `auto` (`_engine.py:157-159`) |

The reader's source selection is in `_engine.py` (line 165 checks `redis`). The full value set of `HFT_MONITOR_SOURCE` (e.g. `hybrid`) is NOT VERIFIED.

## Redis

| Setting | Reader (`monitor/_config_loader.py`) | Publisher (`services/market_data.py`) |
|---------|--------------------------------------|----------------------------------------|
| host | `HFT_MONITOR_REDIS_HOST`, then `REDIS_HOST`, then config, default `localhost` (line 73) | `HFT_MONITOR_REDIS_HOST`, default `redis` (line 726) |
| port | `HFT_MONITOR_REDIS_PORT`, default `6379` (line 76) | `HFT_MONITOR_REDIS_PORT`, default `6379` (line 727) |

The reader defaults to `localhost` and the publisher to `redis` for the same variable. Which one applies in a given deployment is NOT VERIFIED.

- `HFT_MONITOR_LIVE_ENABLED`, default `"0"`; the publisher starts only when it equals `"1"` (`services/market_data.py:721`).

## Configuration

| Variable | Default | Source |
|----------|---------|--------|
| `HFT_MONITOR_SOURCE` | `clickhouse` | `monitor/_config_loader.py:54` |
| `HFT_MONITOR_DATA_SOURCE` | `auto` | `monitor/_config_loader.py:89` |
| `HFT_MONITOR_LIVE_ENABLED` | `0` | `services/market_data.py:721` |
| `HFT_MONITOR_REDIS_HOST` | `localhost` (reader) / `redis` (publisher) | see Redis section |
| `HFT_MONITOR_REDIS_PORT` | `6379` | `monitor/_config_loader.py:76` |
| `HFT_MONITOR_REDIS_MIN_INTERVAL_MS` | `0` (off) | `services/market_data.py:743` |

SSH tunnel support from the old text: NOT VERIFIED, removed.
