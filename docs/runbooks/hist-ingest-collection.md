# Historical 1-minute K and tick collection (Fubon and Shioaji)

Research tooling in `research/data_pipeline/hist_ingest/`. It runs on the research machine, never on THESHOW,
and writes `hft.hist_kbars`, `hft.hist_ticks` and `hft.hist_ingest_watermark` (migration
`20261121_001_create_hist_market_data.sql`; no schema change here). Nothing on the order path is touched.

## Broker limits this tool is built around

Read from the brokers' own documentation on 2026-12-21.

| | Fubon Neo (futopt historical candles) | Shioaji (api.ticks / api.kbars) |
| --- | --- | --- |
| Call rate | 60 historical calls per minute; 429 means wait 1 minute | 50 market-data queries per 10 s (ticks, kbars, snapshots, credit, short sources together); during market hours ticks capped at 10, kbars at 270; over the count, service pauses 1 minute |
| Volume | no traffic quota | daily traffic by 30-day API volume: futures 0 contracts 500 MB, 1-1,000 TX (or 4,000 MXF) 2 GB, more 10 GB (stocks: 500 MB / 2 GB / 10 GB); resets 08:00 on trading days; over it, queries return empty values; repeated overages suspend the IP and person_id |
| Sessions | 7 websocket connections | 5 connections per person_id (each login is one), 1,000 logins a day |
| History | minute bars from 2017-06; one query under 1 year; same-day data from about 17:30 | futures from 2020-03-22 through continuous R1/R2; expired contracts are not in the contract list and cannot be queried |
| Options | per call: product TXO, contractMonth `yyyyMM` / `yyyyMMWn` / `yyyyMMFn`, strikePrice, callPut; no continuous month | listed contracts only |
| No data | HTTP 404, not an empty list; no-trade candles have null prices | empty columns |

The trading engine uses the same Shioaji account. Its quote subscriptions use no traffic, but it holds
connections (`HFT_QUOTE_CONNECTIONS` quote sessions, up to 4, plus its own login), and a suspension of the
person_id would cut it off. That is why the tick collector reserves traffic and refuses to log in past a
connection cap.

## Jobs

`run_scheduled.sh` runs each job under its own flock, after the ClickHouse readiness wait.

### fubon-kbars -> `python -m research.data_pipeline.hist_ingest fubon-plan`

1. Continuous futures, oldest pending day first: TXF, MXF from 2017-06-01 and TMF from 2024-07-29, each as
   `1!` (front month, stored under the bare product as before) and `2!` (next month, stored as `TXF2!` etc.).
2. TXO options, newest expiry first, monthly and Wednesday weeklies by default (`--option-kinds`, Friday weeklies
   opt-in with `weekly_fri`). For each expiry it reads the TXF `1!` range over the series' life (95 days for a
   monthly, 21 for a weekly) and plans CALL and PUT every `--strike-step` (100) from range low minus
   `--strike-margin` (500) to range high plus margin. One daily-candle probe per expiry decides whether the series
   exists; a 404 marks it EMPTY so none of its strikes is fetched. Each option series is stored under its own key,
   e.g. `TXO202612C20000`, with `query_code` the contract month and `contract_code` the TAIFEX code for monthlies
   (`TXO20000L6`).
3. Budget: `--max-calls` (2,400 = 48 minutes at the tool's 50 a minute) and `--max-minutes` (55). When either is
   spent the window in hand stays pending, nothing is marked FAILED, and the next run continues.
4. `until` is the last trading day Fubon has published: today only from 18:00, otherwise the previous weekday.

Size of the option backfill (rough, from a 1,500-3,000 point range over a monthly's life and about 800 over a
weekly's): about 120 calls per monthly expiry and 80 per weekly, so 2017-06 to now is on the order of 50,000
calls including probes, about 3 weeks at one 2,400-call run each weekday evening and two on weekends.
`fubon-plan --plan-only` prints the real plan from the ClickHouse range without logging in.

### shioaji-ticks -> `python -m research.data_pipeline.hist_ingest ticks-plan`

One login per run, and only in a market-closed window:

| Window (Asia/Taipei) | Why |
| --- | --- |
| Mon-Fri 05:10-07:50 | night session over at 05:00; ends before the 08:00 quota reset and the 08:45 open, so it spends the previous quota day's leftover |
| Mon-Fri 13:50-14:50 | day session closed 13:45, night opens 15:00 |
| Sat 05:10 to Mon 07:50 | one quota day covers the whole weekend (reset only on trading days) |

Outside these windows the command exits 2 before logging in. Exchange holidays count as trading days, so a
holiday only loses collection time. The run stops `--window-margin-min` (5) before the window ends.

After login it reads `api.usage()`. If `connections` (including this session) is above `--max-connections` (4,
so one slot stays free for an engine reconnect) or missing, it logs out and exits 3.

Before every call it requires `remaining_bytes >= reserve + safety x expected cost`, where reserve is
`max(--reserve-mb 150 MiB, --reserve-fraction 0.3 x limit_bytes)` and the expected cost is the largest
before/after difference seen for that kind of call in this run (first guesses `--futures-day-cost-mb 40` and
`--option-day-cost-mb 2`, both unmeasured until the first run logs `tick_call_usage`), times `--safety` 1.5.
A call that would not fit marks that day PENDING_QUOTA and ends the run; it is retried on a later run.

Order inside a run:

1. Options first, because they cannot be queried after expiry: the 2 nearest listed TXO expiries, the 21
   strikes nearest the TXF R1 reference price (`--option-strikes 10` each side), calls and puts, for the last 3
   weekdays not yet done (`--option-lookback-days`). That is 84 contracts, so a first run makes up to 252 calls and
   later runs about 84.
2. Then the futures backlog, newest day first: TXF and MXF R1 from 2020-03-23, TMF from 2024-07-29.

`--max-calls` (400) caps one run. The tool's own limiter is 40 queries per 10 s, under Shioaji's 50.

What the reserve leaves for collection per quota day: on the 500 MB tier about 350 MB, on the 2 GB tier about
1.4 GB, minus whatever the engine itself queries. At the 40 MiB first guess per futures day that is roughly 4 or
30 futures days per quota day after the options; the real cost per day replaces the guess once logged.

The old scheduled job used an absolute 500 MiB floor. On an account at the 500 MB tier that floor is met at most
before the first call of a quota day, so the old job could fetch about one day and then stopped; the new reserve
is relative to `limit_bytes`.

## Suggested crontab (research machine, not installed by this change)

```
CRON_TZ=Asia/Taipei
40 18 * * 1-5 /path/to/repo/research/data_pipeline/hist_ingest/run_scheduled.sh fubon-kbars
0 10 * * 6,0  /path/to/repo/research/data_pipeline/hist_ingest/run_scheduled.sh fubon-kbars
20 5 * * 1-5  /path/to/repo/research/data_pipeline/hist_ingest/run_scheduled.sh shioaji-ticks
0 14 * * 1-5  /path/to/repo/research/data_pipeline/hist_ingest/run_scheduled.sh shioaji-ticks
0 6 * * 6,0   /path/to/repo/research/data_pipeline/hist_ingest/run_scheduled.sh shioaji-ticks
```

Environment overrides: `HIST_RESERVE_MB`, `HIST_RESERVE_FRACTION`, `HIST_MAX_TICK_CALLS`,
`HIST_FUBON_MAX_CALLS`, `HIST_ENV_FILE`, `HIST_LOG_DIR`.

## Not verified without a live login

- Fubon: the reply shape for 404 through the SDK (handled both as `statusCode` 404 and as an exception with
  `status_code` 404); the weekly contract-month format `yyyyMMWn` as the n-th Wednesday of the month (if wrong,
  every weekly probe comes back EMPTY and only monthly series are collected).
- Shioaji: the traffic cost of a futures or option tick day; whether `api.usage().connections` counts this
  session (the cap assumes it does); option contract attributes `delivery_date` and `strike_price`, and
  `reference` on the futures R1 contract.

## First run

1. `python -m research.data_pipeline.hist_ingest fubon-plan --plan-only` (ClickHouse read only).
2. `python -m research.data_pipeline.hist_ingest ticks-plan --max-calls 5` in a closed window, then read
   `ticks_plan_start` (limit and remaining) and `tick_call_usage` (cost per call) in the log. `--dry-run` skips
   the ClickHouse writes only; the broker calls and their traffic still happen.
3. Install the crontab above.
