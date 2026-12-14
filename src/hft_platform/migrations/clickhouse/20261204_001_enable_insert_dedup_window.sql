-- Up
-- Why this migration is needed: the WAL loader sends insert_deduplication_token so that
-- replaying a batch after a crash between the ClickHouse insert and the _wal_dedup marker
-- cannot duplicate rows. Plain MergeTree tables created by earlier migrations keep
-- non_replicated_deduplication_window at its default of 0, and ClickHouse then ignores the
-- token without any error (measured on 25.12: the same token sent twice stored 4 rows).
-- No table, column, engine, TTL, or data is created or rewritten: each statement changes one
-- table setting in metadata only. The last 10000 insert blocks per table are remembered.
-- The materialized view targets are listed too because the loader asks ClickHouse to
-- deduplicate dependent materialized views, which only works when the target remembers blocks.

ALTER TABLE hft.market_data MODIFY SETTING non_replicated_deduplication_window = 10000;
ALTER TABLE hft.orders MODIFY SETTING non_replicated_deduplication_window = 10000;
ALTER TABLE hft.trades MODIFY SETTING non_replicated_deduplication_window = 10000;
ALTER TABLE hft.fills MODIFY SETTING non_replicated_deduplication_window = 10000;
ALTER TABLE hft.backtest_runs MODIFY SETTING non_replicated_deduplication_window = 10000;
ALTER TABLE hft.pnl_snapshots MODIFY SETTING non_replicated_deduplication_window = 10000;
ALTER TABLE hft.latency_spans MODIFY SETTING non_replicated_deduplication_window = 10000;
ALTER TABLE audit.orders_log MODIFY SETTING non_replicated_deduplication_window = 10000;
ALTER TABLE audit.risk_log MODIFY SETTING non_replicated_deduplication_window = 10000;
ALTER TABLE audit.guardrail_log MODIFY SETTING non_replicated_deduplication_window = 10000;
ALTER TABLE hft.ohlcv_1m_state MODIFY SETTING non_replicated_deduplication_window = 10000;
ALTER TABLE hft.latency_stats_1m MODIFY SETTING non_replicated_deduplication_window = 10000;

-- Down
-- ALTER TABLE hft.market_data RESET SETTING non_replicated_deduplication_window;
-- ALTER TABLE hft.orders RESET SETTING non_replicated_deduplication_window;
-- ALTER TABLE hft.trades RESET SETTING non_replicated_deduplication_window;
-- ALTER TABLE hft.fills RESET SETTING non_replicated_deduplication_window;
-- ALTER TABLE hft.backtest_runs RESET SETTING non_replicated_deduplication_window;
-- ALTER TABLE hft.pnl_snapshots RESET SETTING non_replicated_deduplication_window;
-- ALTER TABLE hft.latency_spans RESET SETTING non_replicated_deduplication_window;
-- ALTER TABLE audit.orders_log RESET SETTING non_replicated_deduplication_window;
-- ALTER TABLE audit.risk_log RESET SETTING non_replicated_deduplication_window;
-- ALTER TABLE audit.guardrail_log RESET SETTING non_replicated_deduplication_window;
-- ALTER TABLE hft.ohlcv_1m_state RESET SETTING non_replicated_deduplication_window;
-- ALTER TABLE hft.latency_stats_1m RESET SETTING non_replicated_deduplication_window;
