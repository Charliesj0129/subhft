# bot — Telegram Bot

> **Package**: `src/hft_platform/bot/`
> **Files**: 5 (`app.py`, `handlers.py`, `scheduler.py`, `__init__.py`, `__main__.py`)
> **Runtime Plane**: Cold (standalone Docker service, not in trading pipeline)
> **Dependency**: `python-telegram-bot[job-queue]>=21.0` (optional install group `bot`)

## Overview

Standalone Telegram Bot service for interactive market analysis and scheduled report delivery. Runs as a separate Docker container (`hft-bot`), queries ClickHouse for data, and uses the `reports/` pipeline for analysis. Owner-only access control via `HFT_TELEGRAM_CHAT_ID`.

This module is the **user-facing interface** — it composes commands on top of `reports/` (analysis) and `notifications/` (delivery infrastructure).

## Files

| File | Key Exports | Purpose |
|------|-------------|---------|
| `app.py` | `create_app()`, `owner_only`, `get_report_symbols()`, `LatestReportContext` | Application factory, access control decorator, shared state |
| `handlers.py` | `cmd_start`, `cmd_report`, `cmd_report_rule`, `cmd_ask`, `cmd_levels`, `cmd_flow`, `cmd_stop`, `cmd_status`, `cmd_pos` | 9 command handler functions |
| `scheduler.py` | `schedule_jobs()` | Scheduled push jobs (day/night report, heartbeat) |
| `__main__.py` | — | Entry point: `python -m hft_platform.bot` |

## Commands

| Command | Arguments | Description |
|---------|-----------|-------------|
| `/start` | — | Welcome message with available commands |
| `/report` | `[symbol] [day\|night]` | Hybrid LLM report (facts + LLM reasoning + composition) |
| `/report_rule` | `[symbol] [day\|night]` | Rule-based report (no LLM, deterministic reasoning) |
| `/ask` | `<question>` | Follow-up Q&A on the last `/report` result (uses cached `LatestReportContext`) |
| `/levels` | `[symbol]` | Support/resistance levels from 5-day lookback (via `LevelReasoner`) |
| `/flow` | `[symbol]` | Flow summary: U/D ratio, net flow, strongest buy/sell bars, segment breakdown |
| `/status` | — | Bot health: uptime, last report timestamps, ClickHouse connectivity |
| `/stop` | `[reason]` | Writes the kill switch via `kill_switch.activate` (`.state/kill_switch`, `risk/kill_switch.py:36`) and replies with the release token. Downstream engine effect: NOT VERIFIED |
| `/pos` | — | Handler `cmd_pos` (`bot/handlers.py:418`); description NOT VERIFIED |

Arguments default: symbol from `HFT_REPORT_SYMBOLS` (default `TXFR1`, `bot/app.py:95`); the session auto-detection rule is NOT VERIFIED in this pass.

## Scheduled Push

| Job | Time (Asia/Taipei) | Days | Behavior |
|-----|------------|------|----------|
| Day report | 13:50 | Mon–Fri | Pushes hybrid report for all configured symbols |
| Night report | 05:05 | Tue–Sat | Pushes hybrid report for all configured symbols |
| Heartbeat | Every 5 min | All | Logs uptime + last report timestamps |

No-data handling: NOT VERIFIED in this pass.

Multi-symbol: iterates `HFT_REPORT_SYMBOLS` (comma-separated), sends each symbol's report sequentially with 1.5s pacing between message parts.

## Access Control

- `@owner_only` decorator (`bot/app.py:69`) on all 9 command handlers
- Compares `update.effective_chat.id` against `HFT_TELEGRAM_CHAT_ID`
- Unauthorized requests receive "未授權" reply

## Architecture

```
User (Telegram)
  → python-telegram-bot polling
    → handlers.py (command dispatch)
      → reports/pipeline.py (build_hybrid_report_async / build_report)
        → reports/collector.py (ClickHouse queries)
        → reports/facts.py (fact extraction)
        → reports/reasoner.py (rule-based) / reports/llm_reasoner.py (LLM)
        → reports/composer.py (HTML + image composition)
      → Telegram Bot API (send_message / send_photo: NOT VERIFIED)
```

## Docker

```yaml
# docker-compose.yml (excerpt; the service is defined in the file)
hft-bot:
  container_name: hft-bot
  command: ["sh", "-lc", "python -m hft_platform.bot"]
  environment:
    - HFT_TELEGRAM_BOT_TOKEN=${HFT_TELEGRAM_BOT_TOKEN:?HFT_TELEGRAM_BOT_TOKEN must be set}
    - HFT_TELEGRAM_CHAT_ID=${HFT_TELEGRAM_CHAT_ID:?HFT_TELEGRAM_CHAT_ID must be set}
    - HFT_REPORT_SYMBOLS=${HFT_REPORT_SYMBOLS:-TXFR1}
    - HFT_CLICKHOUSE_HOST=clickhouse
    - TZ=Asia/Taipei
```

Also starts a background `/healthz` HTTP server for container liveness probes. Memory limit and dependency settings: NOT VERIFIED in this pass.

Also hosts the Alertmanager -> Telegram bridge (`AlertmanagerBridge`, port 8081; started from the PTB `post_init` hook on the bot's event loop since 2026-11-13) so alerts are delivered while `hft-engine` is stopped. Alertmanager's webhook url is `http://hft-bot:8081/webhook/alertmanager`; `HFT_ALERTMANAGER_BRIDGE_ENABLED=0` leaves it off. See `docs/modules/notifications.md`.

## Configuration

| Variable | Default | Purpose |
|----------|---------|---------|
| `HFT_TELEGRAM_BOT_TOKEN` | — | Bot API token (from BotFather) |
| `HFT_TELEGRAM_CHAT_ID` | — | Owner chat ID for access control |
| `HFT_REPORT_SYMBOLS` | `TXFR1` | Comma-separated symbol list |
