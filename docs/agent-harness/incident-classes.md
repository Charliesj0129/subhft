# What triggered each incident, and its error class

Part of the [agent harness](README.md): the result of task T54 in [stage 0](stages/stage-0.md). It classifies the 65 records of `docs/incidents/incident_inventory.yaml` at `bedcf5beb` by trigger and by the error classes of [determinism.md](design/determinism.md).

**Status:** draft. One model classified the records from their trigger and causal chain; the owner's spot check is open. Line numbers refer to the inventory.

## Findings

- 43 of the 65 records fit none of the eight error classes. The largest groups among them are latches, stops and order slots that nothing releases (9), wrong or missing alerts (6), and threads, sessions or jobs that are not restarted after a failure (5).
- 4 records were triggered by a merged change alone; 33 by time or by an external system. Checks at merge time see the second kind only when tests supply the time or the outside behaviour.
- Proposal: decide whether the groups "latch", "recover" and "alert" become error classes before new checks are ordered.

## Rules

- **Trigger** is what set the failure off, not where the defect was. "Merged change" is used only when the code was wrong as soon as it ran. "None fits" covers internal events such as a fill, a halt, a restart or load, and records whose cause is unknown.
- **Error class** is the class that best fits the mechanism; a second one is named in the note.
- **Uncertain** marks a record that could reasonably be classed otherwise.

## Totals

| Trigger | Records | Share |
|---|---|---|
| merged change | 4 | 6% |
| time | 15 | 23% |
| external system | 18 | 28% |
| deploy or setting | 8 | 12% |
| none fits | 20 | 31% |

| Error class | Records |
|---|---|
| private copy | 1 |
| default for missing data | 7 |
| failure counted as success | 3 |
| several definitions | 7 |
| two wirings | 0 |
| wrong unit or multiple | 1 |
| identifier not unique | 1 |
| research and live differ | 2 |
| no class fits | 43 |

The records that fit no class, grouped:

| Group | What it is | Records |
|---|---|---|
| latch | a latch, stop or order slot that nothing releases | 9 |
| recover | a thread, session or job that ends after one failure and is not restarted | 5 |
| stale | state not refreshed after a roll | 2 |
| sdk | concurrent or repeated calls into the broker SDK | 3 |
| alert | an alert that is wrong, missing or hidden in noise | 6 |
| partial | state restored or sampled in part | 2 |
| other | single cases | 16 |

13 of 65 records are marked uncertain.

## Records

Identifiers are given without the prefix INC-.

| Record | Trigger | Line | Error class | Line | Uncertain | Note |
|---|---|---|---|---|---|---|
| 20260303-clickhouse-mv-memory-limit | none fits | 47 | none: other | 51 | yes | burst load; the same record also has a deploy that dropped settings |
| 20260416-fill-discrepancy-wal-audit | none fits | 74 | failure counted as success | 78 | yes | cause never confirmed |
| 20260421-r47-live-backtest-divergence | external system | 96 | research and live differ | 96 | yes | the trigger is the market and the broker round trip |
| 20260424-r47-backtest-credibility-audit | none fits | 124 | research and live differ | 126 |  | audit, no event |
| 20260424-r47-revalidation-data-inventory | none fits | 145 | none: other | 145 |  | audit, no event |
| 20260427-tmfe6-missing-from-symbols-price-cap | time | 163 | default for missing data | 166 |  | roll |
| 20260523-pool-shard-promoted-to-full-universe | time | 184 | none: other | 184 |  | hourly job |
| 20260615-451-spin-hang | external system | 204 | none: sdk | 204 |  | login limit |
| 20260621-451-reconnect-storm | external system | 231 | none: sdk | 231 |  | login limit |
| 20260725-quote-facade-stranded | external system | 251 | none: recover | 251 |  | failed session refresh |
| 20260729-sdk-reentry-already-borrowed | external system | 274 | none: sdk | 274 |  | SDK call timed out |
| 20260802-0500-close-relogin-storm | time | 293 | several definitions | 293 |  | night close |
| 20260807-pre-open-reconnect-storm | time | 315 | several definitions | 315 |  | pre-open |
| 20260808-two-months-unable-to-trade | time | 337 | none: stale | 337 |  | roll |
| 20260810-order-event-dict-not-serializable | none fits | 360 | none: other | 363 |  | the change that caused it is not recorded |
| 20260810-price-cap-fell-through-for-tmfh6 | time | 379 | default for missing data | 381 |  | expired month codes |
| 20260820-facade-outage-in-boundary-noise | none fits | 401 | none: alert | 403 |  | cause of the outage not recorded |
| 20260821-daily-loss-limits-10x-too-tight | merged change | 419 | wrong unit or multiple | 419 |  |  |
| 20260821-dlq-rows-deleted-after-7-days | deploy or setting | 442 | default for missing data | 444 |  | setting missing on the host |
| 20260821-fills-table-rebuild-reverted-migrations | merged change | 462 | several definitions | 464 | yes | migration written from an old column list |
| 20260821-stormguard-halt-oscillation | none fits | 485 | none: latch | 487 |  | internal state |
| 20260823-unbound-family-read-as-wildcard | deploy or setting | 508 | default for missing data | 513 |  | strategies.yaml deploy |
| 20260824-main-ci-red-five-nights | time | 560 | none: other | 560 | yes | tests that pass only on trading days; the second cause is not named |
| 20260824-telegram-alert-burst-false-alerts | time | 579 | none: alert | 579 |  | session boundary and boot |
| 20260826-daily-loss-stop-never-clears | time | 602 | none: latch | 607 | yes | tripped by a loss, but the failure is the daily boundary |
| 20260826-rust-tick-normalizer-truncation | merged change | 650 | several definitions | 650 |  |  |
| 20260828-restart-turned-realized-pnl-into-drawdown | none fits | 672 | none: partial | 675 |  | restart |
| 20260831-order-session-dead-pending-slots-held | external system | 695 | none: latch | 701 |  | expired token |
| 20260902-reconciliation-deleted-platform-position | deploy or setting | 753 | failure counted as success | 759 | yes | paper venue with the wrong symbol source; also a default for missing data (step 1) |
| 20260904-boot-halt-restart-into-trading | none fits | 805 | failure counted as success | 807 |  | restart with a position mismatch |
| 20260904-order-attribution-unknown | external system | 828 | default for missing data | 833 | yes | broker payload layout |
| 20260904-position-over-cap-could-not-unwind | none fits | 856 | none: latch | 859 |  | position over its cap |
| 20260907-pending-slot-freeze-breaker-open | external system | 879 | none: latch | 886 |  | session error at the paper venue |
| 20260908-exported-drawdown-gauge-diverged | none fits | 934 | several definitions | 936 |  | gauge written on fills only |
| 20260908-order-session-45h-outage | external system | 957 | none: recover | 960 |  | session dropped |
| 20260908-quote-pool-degraded-at-every-close | time | 984 | none: alert | 988 |  | session close |
| 20260908-quote-watchdog-ended-by-one-exception | external system | 1007 | none: recover | 1010 |  | SDK raised once |
| 20260908-reconnect-timeout-below-inner-budget | deploy or setting | 1030 | several definitions | 1030 | yes | the reconnect budget is set in two places |
| 20260908-sdk-session-down-callback-unregistered | external system | 1052 | none: alert | 1056 |  | transport failure |
| 20260908-storm-pinned-by-frozen-drawdown | time | 1075 | none: latch | 1075 |  | trading-date rollover |
| 20260911-peak-drawdown-double-counted-fill | none fits | 1105 | none: partial | 1109 |  | a fill between two marks |
| 20260914-dlq-alert-names-wrong-subsystem | none fits | 1165 | none: alert | 1168 |  | order dead-letter queue grew |
| 20260914-order-rtt-breaker-stale-calibration | external system | 1188 | none: other | 1188 |  | broker latency |
| 20260915-loop-stall-kill-no-stack | none fits | 1207 | none: other | 1207 |  | blocking call unknown |
| 20260918-night-session-tail-outside-reconnect-window | time | 1226 | several definitions | 1228 |  | Saturday wall clock against Friday night session |
| 20260919-r47-stopped-at-contract-expiry | time | 1280 | none: stale | 1283 |  | contract expiry |
| 20260929-r47-phantom-pending-sell-frozen | none fits | 1303 | none: latch | 1306 |  | risk halt with open orders |
| 20261005-timed-out-place-order-accepted | external system | 1322 | none: other | 1325 |  | order accepted after the timeout |
| 20261015-carried-long-relatches-daily-stop | time | 1346 | none: latch | 1349 |  | 05:00 reset |
| 20261021-backup-timeout-disk-full | none fits | 1369 | none: recover | 1372 |  | backup exceeded its timeout |
| 20261021-platform-reduce-only-survived-restart | none fits | 1392 | none: latch | 1395 |  | disk full |
| 20261022-peak-drawdown-halted-winning-day | none fits | 1411 | none: other | 1411 |  | the rule itself was wrong: a requirement error |
| 20261024-theshow-power-outage | external system | 1434 | none: recover | 1437 |  | power loss |
| 20261027-shioaji-179-contractgroup-keyerror | external system | 1457 | none: other | 1457 |  | SDK upgrade changed an interface |
| 20261028-alerts-after-1028-deploy | deploy or setting | 1480 | none: other | 1482 |  | several alerts, causes not in the record |
| 20261029-paper-server-rtt-tail | external system | 1503 | none: other | 1503 |  | paper server latency |
| 20261101-contract-cache-roots-and-dates | external system | 1522 | none: other | 1522 | yes | SDK field types |
| 20261101-l1-frozen-from-stale-rust-state | merged change | 1544 | private copy | 1544 | yes | the change is not recorded; wrong as soon as the live path ran |
| 20261105-delisted-root-freezes-contract-cache | external system | 1567 | none: other | 1570 |  | root left the broker listing |
| 20261109-slo-alerts-never-fire | deploy or setting | 1616 | none: alert | 1616 |  | rule file not loaded on the host |
| 20261109-symbol-metadata-reload-race | time | 1638 | default for missing data | 1643 |  | roll worker; also a race between threads |
| 20261124-loop-stall-step-at-rust-removal-deploy | deploy or setting | 1704 | none: other | 1704 |  | root cause not proven |
| 20261205-wal-replay-crash-duplicates-rows | none fits | 1723 | identifier not unique | 1728 | yes | crash between insert and marker |
| 20261213-container-egress-lost-nftables-flush | deploy or setting | 1778 | none: other | 1778 |  | host firewall changed by an installer |
| 20261217-hotpath-lockstep-cancel-quantity-zero | none fits | 1802 | default for missing data | 1804 | yes | simulated cancel reports quantity 0 for "unknown" |
