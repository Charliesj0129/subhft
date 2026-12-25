# HALT Recovery Runbook

## Overview

When StormGuard enters HALT state, all new order progression is blocked.
Cancel actions remain allowed. This runbook covers identification, verification,
and recovery from a HALT event.

Autonomy control-plane states:
- `STRATEGY_QUARANTINED`: only the offending strategy is isolated; other strategies may continue.
- `PLATFORM_REDUCE_ONLY`: no new opening orders; close/cancel/reconcile/monitoring stay enabled.
- `HALT`: cancel/query/evidence only.

Recovery is explicit. Do not assume the runtime will return to `NORMAL` on its own after a quarantine, `reduce-only`, or `HALT`.

---

## 1. Identify Trigger

### Check StormGuard State Metric

```bash
curl -s http://localhost:9090/metrics | grep hft_storm_guard_state
# Expected output when halted:
#   hft_storm_guard_state{state="HALT"} 1
```

### Check Guardrail Log in ClickHouse

```sql
SELECT
    toDateTime(ts / 1e9) AS event_time,
    trigger_reason,
    strategy,
    symbol,
    details
FROM hft.audit_guardrail_log
WHERE event_time > now() - INTERVAL 1 HOUR
ORDER BY ts DESC
LIMIT 20;
```

### Check structlog Output

```bash
docker compose logs -f hft-engine --since 10m 2>&1 | grep -E 'storm_guard|HALT|halt_trigger'
```

Common trigger reasons:
- `pnl_breach` -- Daily PnL limit exceeded
- `feed_gap` -- Market data feed stale beyond threshold
- `reconciliation_failure` -- Position mismatch between internal and broker
- `manual` -- Operator-initiated halt

---

## 2. Verify Positions

Compare internal position state against broker-reported positions.

### Internal Positions

```sql
SELECT symbol, net_qty, avg_price, realized_pnl
FROM hft.positions
WHERE updated_at > now() - INTERVAL 1 DAY
ORDER BY symbol;
```

### Broker Positions

```bash
# Shioaji
uv run hft admin positions --broker shioaji

# Fubon
uv run hft admin positions --broker fubon
```

### Reconciliation Diff

```bash
uv run hft admin reconcile --verbose
```

If discrepancies exist, record them before proceeding.

---

## 3. Decision Tree

### PnL Breach

1. Confirm realized + unrealized PnL from both internal and broker sources.
2. If PnL breach is genuine:
   - Do NOT resume trading.
   - The platform exit (`risk/loss_exit.py`) sends a FORCE_FLAT for every open
     position every `loss_exit.retry_interval_s` while the stop is latched.
     Check `loss_exit_orders_total` and `loss_exit_unpriced_total` (no fresh
     two-sided book: nothing is sent) and the `loss_exit_emit` log lines.
     To stop it, set `loss_exit.enabled: false` in
     `config/env/prod/strategy_limits.yaml` and send the engine SIGHUP
     (`docker compose kill -s HUP hft-engine`), which reloads the risk config;
     the switch is read on every tick.
   - Flatten remaining positions manually via broker UI if needed.
   - File incident report.
3. If PnL breach is spurious (e.g., stale price, missed fill):
   - Correct position state (see Manual Recovery below).
   - Resume after verification.

### Feed Gap

1. Check feed health:
   ```bash
   curl -s http://localhost:9090/metrics | grep hft_feed_last_tick_age_seconds
   ```
2. If feed is restored and age < threshold:
   - Clear halt via admin command (see below).
3. If feed remains stale:
   - Do NOT resume. Investigate broker connectivity.
   - Check broker API status page.

### Reconciliation Failure

1. Run full reconciliation:
   ```bash
   uv run hft admin reconcile --full
   ```
2. Identify mismatched symbols and quantities.
3. Apply corrections manually or via admin tool.
4. Re-run reconciliation to confirm zero diff.

---

## 4. Manual Recovery

### Step 1: Disable Auto-Flatten

Make sure the system does not automatically close positions during recovery. HALT auto-flatten is
**off by default**: the engine reads `HFT_HALT_AUTO_FLATTEN` (`src/hft_platform/risk/halt_flattener.py`)
and only `1`, `true`, `yes` or `on` enable it. Check that the engine environment does not set it to one
of those; leave it unset or `0`.

```bash
export HFT_HALT_AUTO_FLATTEN=0
```

### Step 2: Reconcile Positions

```bash
uv run hft admin reconcile --apply-corrections
```

Review each correction before confirming.

### Step 3: A restart is not a release

Do not restart the engine to clear a HALT. The durable stops (data loss,
reconciliation mismatch, operator kill switch, daily loss limit) are files on
disk and survive a restart by design. Any restart that is still needed follows
`.agent/rules/41-deployment.md` (stop, wait 60 s, start; never
`docker compose restart`).

### Restart: automatic recovery, no operator step

With `HFT_AUTO_RECOVERY_ENABLED` unset or `1` (the default), every boot with
the order path enabled recovers on its own
(`src/hft_platform/execution/auto_recovery.py`, wired in
`src/hft_platform/services/system.py`):

1. Before the order session logs in, StormGuard enters HALT under the
   boot-recovery hold (`engage_boot_recovery_halt`, reason
   `BOOT_RECOVERY: restart`). NEW is blocked; cancels and reduce-only orders
   pass.
2. `StartupPositionVerifier.recover()` loads the checkpoint as before. On a
   checkpoint/broker quantity mismatch it keeps the checkpoint quantity
   (`action: kept_local_conflict`) and does not latch the kill switch. Its
   remaining refusals (account attribution, settlement unproven, broker
   unavailable) no longer latch either: the coordinator resolves them.
3. After exec_router starts, the coordinator lists the broker's working orders
   (`list_open_orders`), cancels each exactly once, then polls open orders and
   positions until two identical snapshots with no working order are at least
   `HFT_AUTO_RECOVERY_QUIESCENCE_MS` (default 2000 ms, above the measured
   submit-ack P99 of about 700 ms) apart.
4. It compares `PositionStore` with the broker positions. When they agree it
   goes on. When they differ by exactly the fills the broker's deal records
   prove a crash lost, it applies those fills and goes on ("Fills a crash lost"
   below). Otherwise nothing is replaced: the attempt ends
   `position_conflict`, only cancels are sent, and after 3 such attempts in a row
   (time for a late fill to arrive) the `reconciliation_mismatch` latch is set
   with both books as evidence. The broker's quantities are loaded only after a
   person approved it (Step 4, `--adopt-broker`).
5. One more snapshot one window later must equal the last, the raw exec queue
   must be empty, no fill may have been applied meanwhile, and the store must
   equal the broker. Then strategies exposing `seed_local_pos` receive their
   own quantity, the hold is released, HALT de-escalates through the normal
   StormGuard cooldown (any other hold still blocks it), and the periodic
   checkpoint writer starts. No checkpoint is written before this point.

Any failed check keeps HALT and retries with exponential backoff (1 s doubling
to `HFT_AUTO_RECOVERY_BACKOFF_MAX_MS`, default 60000 ms). Watch:

| Metric | Meaning |
|---|---|
| `auto_recovery_state` | 0 not run, 1 recovering, 2 armed, 3 retrying after a failure |
| `auto_recovery_boot_hold` | 1 while the boot hold blocks new orders |
| `auto_recovery_consecutive_failures` | failed attempts since the last success |
| `auto_recovery_attempts_total{result}` | `armed`, `mock_in_live`, `open_orders_unsupported`, `broker_query_failed`, `not_quiescent`, `exec_backlog`, `fill_during_seed`, `verify_mismatch`, `position_conflict`, `strategy_seed_failed`, `internal_error` |
| `auto_recovery_cancels_total` | cancels issued for working orders found at restart |
| `auto_recovery_repaired_fills_total` | lost fills applied from the broker's deal records at restart |

Two results never clear by retrying alone: `mock_in_live` (no SDK session
under `HFT_ORDER_MODE=live`, where an empty order list proves nothing) and
`open_orders_unsupported` (the client class defines no `list_open_orders`;
both Fubon clients define one, see below). Under `HFT_ORDER_MODE=sim` the broker account
cannot confirm paper positions, so the store is not overwritten from it; the
order checks still apply. `HFT_AUTO_RECOVERY_ENABLED=0` restores the legacy
latch-and-operator path below; rollback is a restart with that flag.

#### Fubon open-order listing

The Fubon clients list working orders with `sdk.futopt.get_order_results`, queried once per
market (`Future`, `FutureNight`, `Option`, `OptionNight`). The answer holds every order of the
day, so each row is mapped by status in `feed_adapter/fubon/open_orders.py` and only orders
not proven closed are returned (with the broker order number, sequence number and `user_def`
token; cancel hands the SDK the row the listing carried):

| Status | State | Returned |
|---|---|---|
| 0, 4, 10 | open | yes |
| 30 cancelled, 40 cancelled after a partial fill, 50 filled, 90 failed | closed, only with the fill evidence the status implies (40 and 50 need `filled_lot` > 0, 90 needs it 0 or absent) | no |
| anything else, a missing or non-integer status, or a closed status without its evidence | unknown | yes |

Fail closed: an error envelope, `None` or a non-list from any one market, no SDK session or no
account raises, so the attempt ends `broker_query_failed` and recovery retries. An unknown order is
cancelled once and then keeps the book non-quiescent (`not_quiescent`), so the engine stays in HALT.
Prices are scaled int x10000, quantities int lots, and the exchange time is `date` plus
`last_time` read as Taipei time.

Only statuses 10 and 30 appear in the SDK's own examples; 0, 4, 40, 50 and 90 are unconfirmed.
Before trusting rearm on Fubon, run `scripts/roadmap/fubon_open_orders_probe.py` on the TEST
environment (read-only: login, `get_order_results`, logout; it refuses live mode and any host but
`neoapitest.fbs.com.tw`) with at least one order in each state, and compare the printed `state`
with what the broker shows. A wrong code keeps HALT; the case to catch is a working order whose
code the table lists as closed.

#### Fubon positions

The recovery position check reads each broker position's `code` and `quantity`. The Fubon account
gateway (`feed_adapter/fubon/account_gateway.py`) reads `query_single_position` and folds its SDK
`Position` rows into one record per trading symbol:

| SDK row | Record |
|---|---|
| `symbol` (product code, for example `FITX`) plus `expiry_date` (and `strike_price`, `call_put` for options) | `code`, the trading symbol from `sdk.futopt.convert_symbol` (`TXFL6`) |
| `buy_sell` (`Buy` or `Sell`) and `orig_lots` | `quantity`, signed int lots (long +, short -), summed over the symbol's rows |
| `price` (cost) | `price`, scaled int x10000, volume-weighted over the net side; 0 when flat or a row has none |

A long and a short row of one symbol net to one record; an empty list is a flat book. Fail closed:
an unknown direction, a non-integer or negative `orig_lots`, a `tradable_lot` above `orig_lots`, an unreadable
price, a symbol that `convert_symbol` cannot map (or a two-leg spread row), an error envelope or no
SDK session all make `get_positions()` return `None`, so the attempt ends `broker_query_failed` and recovery
retries. A Fubon account that holds a position now reaches rearm with the broker positions as truth.

Unconfirmed against a live response: `orig_lots` is read as the lots held (`tradable_lot` shrinks while a closing
order rests, and recovery cancels working orders before it reads positions), and `convert_symbol` is the only
product-to-contract mapping; a product it rejects keeps HALT.

#### Fills a crash lost

The checkpoint can be up to 60 s old, so a crash shortly after a fill restores a book
without it. On Shioaji the engine resolves this itself when the broker's deal records
(`list_fill_records`) prove it (`src/hft_platform/execution/proven_repair.py`). All of
this must hold:

- The checkpoint lists the deals its positions contain (`applied_fills`). The list
  starts when recovery arms on a book equal to the broker's. A checkpoint without it,
  such as the first one after this version is installed, proves nothing.
- Every deal after that start and not in the list has a full identity, whole quantity,
  price, exchange time and this account, and traded after every deal in the list.
- The platform's own order records name exactly one strategy for it
  (`order_attribution.jsonl`, beside the order id map, one day). A deal without an
  order record is never given to `MANUAL`.
- The restored book plus exactly these deals equals the broker's for every symbol.

The evidence is written first, as a `proven_repair` line in `audit.jsonl` of the latch
directory. The fills then go through the execution router. A crash in between repeats the
same repair from the same checkpoint (same `repair_id`). The remaining boot checks still
run, and a latch that was already set stays set.

Otherwise the attempt ends `position_conflict` and its detail says what was missing, after
`not proven by deals:`. Fubon always ends there: its SDK gives order status and filled lots,
but no identity or exchange time per deal. A repair happens at boot only, not when a running
engine enters recovery again. Until the first attempt has ended, the periodic reconciliation
holds new orders for a difference but does not write the `reconciliation_mismatch` latch.

The two latches end like this:

| Latch | Ends when | Log line |
|---|---|---|
| `daily_loss` | the first 05:00 Taipei roll after it was written, once the daily-loss validator has released its stop for the new day (it does so only on a complete valuation) | `daily_loss_latch_released_at_day_roll` |
| `reconciliation_mismatch` | a person confirmed it (Step 4) **and** `HFT_RECON_LATCH_RELEASE_AFTER_CLEAN` (default 2) consecutive trusted reconciliations found no discrepancy | `reconciliation_latch_released` |

Both write the same audit line as an operator release, with actor
`engine:day_roll` or `engine:reconciliation`.

### Kill switch: what the engine does on its own

While the kill switch is set (`hft risk halt`, Telegram `/stop`, or the startup
recovery gate), `loss_exit` on every supervise tick:

1. cancels every order resting at the broker (`loss_exit_cancel_resting`),
   retried every `retry_interval_s` while it is still live;
2. closes every open position with FORCE_FLAT (`loss_exit:kill_switch`), but
   only when a person set the switch (the file's `actor` is `cli` or
   `telegram`) and a reconciliation in the last
   `max(15 s, 3 x check_interval_s)` found the platform's positions equal to
   the broker's. Otherwise it sends no closing order and sets
   `kill_switch_flatten_blocked` to 1 (alert `KillSwitchFlattenBlocked`, log
   `kill_switch_flatten_blocked` with the actor). The startup recovery gate
   (`actor` `startup_position_recovery`) never closes anything, even after a
   later `/stop`: that process does not trust its own position store.

Under a paper order mode (`HFT_ORDER_MODE=sim`) a local position the broker
cannot hold is never confirmed, so the switch only stops and cancels. When the
alert fires, compare `hft risk status` with the broker; `hft ops flatten`
closes the positions once they are right. `loss_exit.enabled: false` turns
these kill-switch orders off with the rest of the automatic exit.

### Step 4: Release a durable stop by hand

```bash
hft risk status                      # kill switch, latches and halt causes, each with its token
hft risk rearm daily_loss --token <token> --reason "<why it is safe>"
hft risk rearm reconciliation_mismatch --token <token> --reason "<why it is safe>" [--adopt-broker]
hft risk rearm <halt cause> --token <token> --reason "<why it is safe>"
hft risk resume --token <token> --reason "<why it is safe>"   # operator kill switch
```

Every release quotes the token `hft risk status` printed for that stop. The
token is derived from the latch record, so if the stop was rewritten after you
read it (a Telegram `/stop`, the engine's startup gate) the release is refused
and you read the status again. Latches live in `.state/manual_latches/`
(`HFT_MANUAL_LATCH_DIR`); each release appends a line to
`.state/manual_latches/audit.jsonl`, and a kill-switch release to
`.state/kill_switch_audit.jsonl`. The engine reads
the directory on every supervise tick, so a release takes effect without a
restart: HALT then de-escalates through the normal StormGuard cooldown. Watch
`manual_latch_active{latch=...}` go to 0.

For `reconciliation_mismatch`, `rearm` is a confirmation, not a release: the
engine still waits for clean reconciliations. `--adopt-broker` also approves
replacing the platform's positions with the broker's; compare both books first.
An approval covers the books `hft risk latches` lists under the latch, and one adoption. If either
book changed since, nothing is replaced: the latch gets the new books and a new token, and needs a
new review. When the latch's own record is damaged, `rearm` with the listed token (often
`unreadable`) replaces the record without releasing it, then run `hft risk latches` and rearm with the new token.
Correcting the books does not resume trading by itself: any other open cause
still holds HALT.

`daily_loss` ends on its own (see Step 3). `daily_loss` holds HALT until both the latch is gone and the
05:00 Taipei roll has cleared the day's stop; releasing it the same day does
not resume trading. While it is present, `loss_exit` keeps closing open
positions.

#### Halt causes

Every reason StormGuard is halted for is one file in `.state/halt_causes/`
(`HFT_HALT_CAUSE_DIR`, `src/hft_platform/risk/halt_causes.py`), written before
the HALT call returns. HALT lasts until the last one is released, each release is
a line in `audit.jsonl` there, and a restart restores them all with the cooldown
and the healthy checks starting over. `hft risk latches` prints how each ends:

| `ends=` | Causes | Released when |
|---|---|---|
| `auto` | `order_queue_full`, `risk_queue_full`, `event_bus_overflow`, `raw_queue_drops`, `md_worker_crash`, `reconciliation_unavailable`, `component_crash` | `HFT_STORMGUARD_HALT_COOLDOWN_S` passed since the last trigger, then `HFT_HALT_AUTO_RELEASE_HEALTHY_TICKS` (default 10) consecutive supervisor ticks found the fault gone |
| `day_roll` | `daily_loss` | the 05:00 roll, once the validator released its stop; `rearm` is refused |
| `reconciled` | `fills_lost`, `fills_delayed` | a person confirmed **and** positions are reconciled |
| `manual` | `recorder_data_loss`, `other_*` (crash loop, lost session lease, any reason not listed here), any damaged record | a person confirmed |

A confirmation counts only for triggers before it; after a new trigger, confirm
again. A feed gap or latency alone raises STORM, not HALT, so it has no cause here.
`store_unreadable` means the directory cannot be listed: repair it, then
restart; it has no token. Deleting files there by hand does not release a running
engine and leaves no audit line.

### Step 5: Clear Manual Re-Arm Lock

Only after reconciliation is clean, dependency health is green, and evidence capture is complete:

```bash
hft ops autonomy-status              # prints platform_token
hft ops rearm-platform --token <platform_token> --reason "<why it is safe>"
hft ops rearm-strategy --strategy-id <strategy_id>
```

The platform re-arm is appended to `rearm_audit.jsonl` beside
`runtime_state.json` before the flag is cleared.

The platform re-arm takes effect in the running engine on its next supervisor
tick (log `platform_reduce_only_force_cleared`); no restart is needed, and a
restart would re-arm everything that does not survive one.

If the platform remains in `HALT`, keep trading disabled and continue incident handling.

---

## 5. Post-Recovery Checklist

- [ ] Root cause identified and documented
- [ ] Position reconciliation shows zero diff
- [ ] StormGuard state is NORMAL
- [ ] `hft ops autonomy-status` shows no pending manual re-arm requirement
- [ ] PnL figures match between internal and broker
- [ ] Metrics pipeline is healthy (Prometheus scraping, Grafana panels green)
- [ ] WAL directory is not growing unboundedly
- [ ] ClickHouse inserts are succeeding
- [ ] Incident report filed (if PnL breach or data loss)
- [ ] Lessons learned appended to `.agent/memory/lessons_learned.md`
- [ ] Team notified via Slack/PagerDuty resolution
