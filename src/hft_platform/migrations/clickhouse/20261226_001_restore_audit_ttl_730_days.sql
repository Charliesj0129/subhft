-- src/hft_platform/migrations/clickhouse/20261226_001_restore_audit_ttl_730_days.sql
-- Puts the retention of three audit tables back to 730 days, which
-- 20260302_001_add_ttl_policies.sql set as the compliance minimum.
-- 20260427_001_audit_schema_alignment.sql rebuilt the tables with 90, 365 and
-- 180 days and gave no reason. Rows already expired are not brought back.
--
-- MODIFY TTL recalculates the expiry of existing parts by default
-- (materialize_ttl_after_modify = 1), as a background mutation. Without that,
-- old parts would keep their old expiry and still be deleted.
-- Up
ALTER TABLE audit.risk_log
    MODIFY TTL toDateTime(ts_ns / 1000000000) + INTERVAL 730 DAY DELETE;

ALTER TABLE audit.guardrail_log
    MODIFY TTL toDateTime(ts_ns / 1000000000) + INTERVAL 730 DAY DELETE;

ALTER TABLE audit.orders_log
    MODIFY TTL toDateTime(ts_ns / 1000000000) + INTERVAL 730 DAY DELETE;

-- Down
-- Lowering the retention again deletes rows; do it only on purpose.
