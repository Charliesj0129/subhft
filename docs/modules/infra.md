# Module: infra

## Purpose

Low-level infrastructure utilities. Currently hosts the shared ClickHouse client factory.

## Contents

- `ch_client.py` — ClickHouse client factory: `get_ch_config()` (ch_client.py:116) and `get_ch_client()` (ch_client.py:134). Retry behavior NOT VERIFIED in this pass.

## Used By

- `recorder/writer.py` — hot-path recording of market data and executions.
- `order/shadow_writer.py` — shadow-mode order record persistence.
- `ops/backup.py` — backup orchestration against ClickHouse.
- `monitor/_config_loader.py` — monitor TUI ClickHouse configuration.

## Notes

Not latency-critical. The float/Decimal allowance and the writer-boundary conversion claim are NOT VERIFIED; AGENTS.md Law 4 requires scaled-int prices.
