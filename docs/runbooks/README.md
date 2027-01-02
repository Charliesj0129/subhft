# Operations: bitter lessons

What incidents taught us, one place per subject. The old runbooks are in git history. Deploys:
[deployment.md](deployment.md). Stopping order flow: [emergency-stop.md](emergency-stop.md). Incident reports: [docs/incidents](../incidents/README.md).

Not lessons, kept because code or tests read them: [research handbook](alpha-development-workflow.md),
[backtest engines](backtest-engine-selection.md), [npz formats](npz-formats-2026-05-06.md),
[c75 decision](c75-depth-parity-decision-2026-05-06.md), [SDK version diff](shioaji-version-diff.md) (generated) and
`shioaji-release-decisions.yaml`.

## Feed and broker sessions

- **`FeedState=CONNECTED` lies.** It is true while any one facade is up. One facade was dark for 24 h (2026-07-25) with no
  alert: the pool-wide event rate stayed above zero and `hft_quote_conn_subscribed_count` survives a logout. Read
  `hft_quote_conn_logged_in` and `hft_quote_conn_last_data_age_s` per `conn_id`.
- **A loop must not exit on the state it is there to repair.** The refresh thread and the quote watchdog both ran
  `while logged_in`, so one failed login ended them for good. A dead `session_refresh` thread is abnormal at any hour; a
  logged-out facade in a closed market is not.
- **A stalled writer freezes a gauge, it does not remove it.** `market_trading_hours_active` and the per-facade gauges keep
  their last value when their publisher dies, which silences every rule gated on them. Alert on a counter of the writer.
- **`451 Too Many Connections` comes from our own simultaneous logins.** Logins are now jittered and serialised within one
  process. Restarting again while sessions are exhausted makes it worse.
- **All facades down and the host is fine: suspect container egress, not the broker.** Run `make host-preflight`.
- **Broker quotas can cost the trading account.** Repeated traffic overruns suspend the person_id that the engine uses
  too. Historical downloads run only in a closed market, with a traffic reserve and a free connection. Fetch options
  first: expired contracts cannot be queried.

## Halt and re-arm

- **A restart does not clear a HALT, and is not a release.** Data loss, reconciliation mismatch, kill switch and daily loss
  are latched on disk by design. `recorder_data_loss` re-latches on every boot until it is re-armed.
- **HALT lasts until its last cause ends, and each cause ends on its own terms.** `hft risk latches` lists every cause,
  how it ends and its token; release one with `hft risk rearm <cause> --token <token> --reason "<why>"`. The
  table is in [unit 08](../roadmap/p0/unit-08.md#how-each-halt-cause-ends). Never delete the files by hand: that
  leaves no audit line, and without `.state/kill_switch` the next boot trades.
- **When the books disagree, neither is replaced.** Only cancels are sent. For `reconciliation_mismatch`, `rearm` is a
  person's confirmation, and two clean reconciliations must follow. Compare both books before you add
  `--adopt-broker`: it replaces the platform's positions with the broker's, once, and only the books you read.
- **`daily_loss_unknown`: correct the clock first, then release.** The release trusts the clock as it reads then. If the
  state file was damaged, the day's loss counts from zero after the release; the damaged file is kept next to it as
  `daily_loss_state.json.unreadable.<ns>`. A forced close and a cancel still go out while it holds.
- **Fix the cause, then re-arm, with the token of the state you just read:** `hft ops autonomy-status`, then
  `hft ops rearm-platform --token <platform_token> --reason "<why>"`. The running engine applies it on its next tick;
  confirm `platform_reduce_only_force_cleared` in the log and `manual_rearm_required` 0. For a durable stop, read
  `hft risk status` first; a stale token is refused.
- **The kill switch closes positions only when it trusts them.** If the platform and the broker disagree, it stops and
  cancels but sends no closing order, and `kill_switch_flatten_blocked` is 1. Correct the positions, then
  `hft ops flatten`. In `sim` a paper position is never confirmed.
- **An empty order list without a broker session proves nothing.** Startup recovery stays in HALT on `mock_in_live` and
  `open_orders_unsupported`; retrying does not clear them.
- **Do not restart while `strategy_quarantine_undurable` is 1.** The quarantine exists only in memory, so a restart
  releases the strategy without anyone's approval. Check the disk and who holds the state-file lock.
- **Read autonomy state inside the container.** A test run on the host (2026-07-08) left a fake `runtime_state.json` that
  looked like a real latch.
- **Holding an expiring contract in HALT: restart after 13:30 on delivery day, not before.** Before, the old loss is
  loaded again; after, the settled position is dropped, but its settlement PnL is not booked.

## Contracts and symbols

- **A runtime job must not rewrite the canonical `config/symbols.yaml`.** The hourly refresh once promoted one facade's
  shard to the full universe and corrupted the partition (2026-05-23).
- **A partial broker answer is not a smaller market.** On 2026-11-02 a refresh wrote a contract cache with no TXF or MXF,
  and the pool ran a whole night on a file last edited in April. A rewrite that drops a root or half a category is now
  refused. `hft_quote_pool_universe_source{source="canonical"}` 1 means the pool is on that last fallback.
- **The front month changes at 13:30 on delivery day, not at midnight,** and a holiday moves the third Wednesday. A bound
  strategy is not proof: `strategy_bound_live_symbols` read 1 for a dead contract (2026-09-16). Trust
  `front_month_subscribed` and `front_month_strategy_on_front`.
- **The hourly contract poll cannot work.** The SDK needs exclusive ownership that our subscriptions never give up
  (100 of 100 calls failed). Contracts are as fresh as the last login.
- **A "running" flag is not a thread.** The refresh thread died on 2026-12-13 and its gauge stayed 1 for 32 h. It does not
  restart by itself.
- Test an alert threshold against real cadence before shipping it: the 3 h staleness rule would have fired every night.

## Recorder and disk

- **WAL pressure measures the size of files in the WAL root, not free disk.** A never-pruned loader manifest (165 MB plus
  its copies) reached the 500 MB halt level with 125 GB free, dropped 9 rows and latched reduce-only (2026-07-24). Look
  for large files that are not `.jsonl` before blaming ClickHouse.
- **At the halt level rows are dropped, not delayed.** Check `disk_pressure_level` and `WALFirstWriter HALT`, then compare
  row counts in ClickHouse before closing the incident.
- **Move the manifest only while the loader is stopped;** a running loader writes the whole set back.
- **ClickHouse system logs have no TTL by default.** `trace_log` and `text_log` grew to 123 GB and filled the disk
  (2026-03-02). Keep `config/clickhouse_system_logs.xml` mounted, keep the weekly cleanup cron, and keep WAL archives for
  7 days; 30 days does not fit.
- **ClickHouse down does not stop trading** in `wal_first` mode. In `direct` mode the recorder drops rows.
- **A service-level `environment` hides the shared one.** The wal-loader lost its ClickHouse port that way (2026-03-03).
  Memory-limit errors (code 241) were cured by `wal_first` and one replay worker, not by more retries.
- **If the same file name is already archived, reconcile both files and the table before replaying.** Old dead-letter
  copies can hold rows that were already inserted.

## Alerting

- **An alert path cannot report its own death.** Alertmanager, the bot and Telegram share one Docker network. If Telegram
  is quieter than the market, read Prometheus `/alerts` directly. There is still no check from outside the host.
- **An alert nobody can act on is noise; an alert muted off-hours is late.** Muted routes hid the 2026-12-13 outage.
- `rule_files` that match nothing are not reported. After a change, confirm the rule and its scrape target are listed.
- Duplicate Telegram messages are usually Alertmanager retries. Never silence `PlatformReduceOnlyActive` or
  `ManualRearmRequired` while they still need a person.
- Never paste container environments or full compose output into a chat or ticket.

## Live trading

- **Live is a human decision, never a side effect.** It needs `HFT_MODE=live`, `HFT_ORDER_MODE=live` and
  `HFT_LIVE_CONFIRM`; only `disabled` prevents order dispatch.
- Prove CA activation and the order, fill and reconciliation path in `sim` first. Start with one lot, in the day session,
  with a person watching; stop on the first discrepancy.
- **Submitted is not cancelled.** R47 left stale quotes resting for 41 to 79 s because the cancel path stopped inside the
  gateway (2026-04-21). Measure order lifetime at the broker, not intent emission.
- A rollback of a strategy is weight 0 and disabled, by config reload. No restart.

## Research gates

- **A backtest that ends the day with inventory must mark it to market,** and a flat 0.5 queue fraction flatters makers.
  Use the calibrated queue table and look at the worst days, not the mean.
- **Never lower a cost floor or turn off strict latency to pass a gate.** Broker latency is asymmetric: P95 about 395 ms to
  place and 59 ms to cancel.
- **Research, replay and live must compute the same thing.** Do not promote while the parity gate is red, and do not widen
  its tolerance to make it green.
- **A forced promotion is research only.** Such files once could be copied into live config by accident; they now go to
  `research/forced_promotions/` with weight 0, and CI rejects them under `config/live/`.
- An alpha's `manifest.yaml` status is the truth; every ledger and index is derived.
- The order and fill audit columns come from two migrations. Apply both or neither; the recorder refuses a half state.

## Credentials

- `env_file` hands every service the whole file. The bot and monitor blank the broker variables and mount code read-only,
  because a writable `src` in a network-facing process is code execution in the engine.
- The same password exists under several names; rotate them together, ClickHouse first. Old copies of an env file still
  hold secrets.

## Runtime

- **A live process is not a working one.** Tasks can die while the container stays healthy. Read `execution_router_alive`,
  `execution_gateway_alive` and the event rates.
- The free-threaded 3.14t image has never run the engine. Never check it with `PYTHON_GIL=0`: that hides the import that
  turns the GIL back on. Below 3.14.11 an asyncio race can segfault it.
- With gateway HA only the lease holder may dispatch; the standby rejecting with `NOT_LEADER` is correct.
- Drill logs go to `outputs/drills/`, not `/tmp`, so that failed runs are kept.
