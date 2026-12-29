# migrations — ClickHouse DDL Management

> **Package**: `src/hft_platform/migrations/`
> **Runtime Plane**: Persistence

## Overview

Sequential ClickHouse DDL management with 28 SQL migration files (1,199 lines). Applied through `apply_schema()` (`recorder/schema.py`, called from `recorder/writer.py:425`); boot-time timing NOT VERIFIED (`services/bootstrap.py` has no migration reference).

## Migration Files

Located in `src/hft_platform/migrations/clickhouse/`:

| Table | TTL | Purpose |
|-------|-----|---------|
| `hft.market_data` | 6 months | Tick and bid/ask events |
| `hft.orders` | 365 DAY | Order lifecycle events |
| `hft.fills` | none, on purpose | Trade execution records |
| `hft.trades` | 365 DAY | Trade records |
| `audit.orders_log`, `audit.risk_log`, `audit.guardrail_log`, `audit.alpha_gate_log`, `audit.alpha_promotion_log`, `audit.alpha_canary_log` | 730 DAY | Audit trail |
| `hft.backtest_runs` | 90 DAY | Backtest runs |
| `hft.latency_spans` | 90 DAY | Latency spans |
| `hft.ohlcv_1m_state` | 365 DAY | OHLCV 1-minute state |
| `hft.config_snapshots` | 1 YEAR | Startup config capture |

## Usage

Migrations are applied by the ClickHouse writer through `apply_schema()`; boot-time timing NOT VERIFIED. Manual replay:

```bash
docker compose run --rm wal-loader  # Replay WAL after CH downtime
```

## Schema Rules

- Runtime schema source of truth: `src/hft_platform/migrations/clickhouse/`
- Schema changes must preserve replay compatibility for existing WAL files (rule text NOT VERIFIED against source)
- `migrations/clickhouse/*.sql` is append-only DDL source (`AGENTS.md`, protected edits)
