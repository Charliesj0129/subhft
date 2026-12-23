# AGENTS.md — HFT Platform

Production HFT platform for Taiwan markets (TAIFEX, TWSE) via Shioaji and Fubon.
Money-facing: a mistake on the order path is real financial loss.
Run `make harness-check` for changes to agent instructions, hooks or gates.
Both `make check` and `make ci` include it. Register gates in `scripts/gates.toml`.
Claude hooks are client-specific. Every agent must follow the red lines below.

## Red lines (owner only)

- Live trading: never arm or start live order flow (`HFT_ORDER_MODE=live`, `hft run live`).
- Secrets: never read, print, or commit `.env*`, `config/settings.py`, or credential variables.

## Facts a check cannot catch

- Prices: events are scaled int x10000; research ClickHouse raw data is x1,000,000;
  option strikes use another scale. Convert explicitly at every boundary.
- Book depth varies 0-5 levels; never assume L5.
- Broker SDK callbacks run on broker threads; they enter the loop only via
  `call_soon_threadsafe`.
- `HFT_ORDER_MODE=sim` does NOT stop orders from being dispatched; only `disabled` does.
  HALT blocks new orders; cancels stay allowed.
- Order, risk, and execution paths fail closed: an unknown state rejects, never defaults to allow.
- Recording never blocks the hot path; ClickHouse failure falls back to WAL, and replay is idempotent.

## Working rules

- The working tree may hold someone else's uncommitted work: don't touch dirty files
  you did not change; use a worktree (`~/hft_worktrees/<theme>`) for larger work.
- A bug fix comes with a test that fails before the fix and passes after.
- Research verdicts are faithful: never relax a pre-registered gate to improve a result.
- Where each stage starts, its tests and how to watch it: `docs/feature-map.md`.
- Report what you ran and its output; say what you did not verify.
