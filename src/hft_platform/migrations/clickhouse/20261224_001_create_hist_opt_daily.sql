-- src/hft_platform/migrations/clickhouse/20261224_001_create_hist_opt_daily.sql
-- TAIFEX daily option market data (optDataDown, the exchange's free daily
-- download): one row per listed series, session and report day, from
-- 2017-06. It lists every series the exchange had up, traded or not, so it
-- is both research data (settlement, open interest, last best bid/ask) and
-- the list the Fubon 1-min K plan fetches from instead of a strike-range guess.
--
-- Prices are Int64 x1,000,000 (research ClickHouse scale); -1 means the
-- exchange gave no value ("-"). strike_points is the strike in index points,
-- unscaled. session: day = 一般, night = 盤後, as labelled by the report
-- (report_day is the exchange's 交易日期 as written).
-- ReplacingMergeTree on ingest_ts: re-downloading a month replaces, never
-- duplicates. Read with FINAL. No TTL: this is the long-term archive.
-- Up
CREATE TABLE IF NOT EXISTS hft.hist_opt_daily (
    source LowCardinality(String),
    report_day Date,
    root LowCardinality(String),
    contract_month LowCardinality(String),
    strike_points Int32,
    call_put Enum8('C' = 1, 'P' = 2),
    session Enum8('day' = 1, 'night' = 2),
    open_scaled Int64,
    high_scaled Int64,
    low_scaled Int64,
    close_scaled Int64,
    volume Int64,
    settle_scaled Int64,
    open_interest Int64,
    best_bid_scaled Int64,
    best_ask_scaled Int64,
    ingest_ts Int64
) ENGINE = ReplacingMergeTree(ingest_ts)
PARTITION BY toYYYYMM(report_day)
ORDER BY (source, root, report_day, contract_month, strike_points, call_put, session);

-- Down
-- DROP TABLE IF EXISTS hft.hist_opt_daily;
