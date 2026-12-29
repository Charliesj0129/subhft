# R47 Fix: Validation Targets

Baseline and targets for the fix of [the 2026-04-21 divergence](2026-04-21-r47-backtest-live-divergence.md)
(`10dc8dc4` stale-quote reconciler, `299f4086` latency profile in `MakerEngine`). The deployment steps are in git history.

| Order lifetime, ms | p50 | p95 | max |
|---|---|---|---|
| BUY before the fix | 315 | 7057 | 41323 |
| SELL before the fix | 460 | 32362 | 78736 |
| Target after the fix, either side | - | < 1500 | < 5000 |

Expected after the fix: `hft_strategy_stale_cancels_total` above zero within a minute, `hft_strategy_inflight_oids` at most
1 in steady state, `hft_order_cancel_already_terminal_total` below 1 per minute (it was about 23 per hour).

**Lesson:** the pass criterion is that no order rests for 41 s again, not that the day is profitable.
