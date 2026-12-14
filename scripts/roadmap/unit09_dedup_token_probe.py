"""Measure insert deduplication token behaviour on a real ClickHouse engine.

Runs clickhouse-local on a temporary directory with every repository migration
applied, then replays inserts the way a restarted loader does: each insert is a
separate process on the same data path. It uses the SQL SETTINGS clause with the
settings the loader sends, not the HTTP client, and no network.
"""

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from hft_platform.core import timebase
from hft_platform.recorder import _loader_batch
from hft_platform.recorder._loader_replay import dedup_settings, dedup_token, replay_content_hash
from hft_platform.recorder.schema import MIGRATIONS_DIR, _extract_up_statements

NEW_MIGRATION = "20261204_001_enable_insert_dedup_window.sql"
ORDER_COLUMNS = "order_id, strategy_id, symbol, side, price_scaled, qty, status, ingest_ts, latency_us"
TICK_COLUMNS = "symbol, exchange, type, exch_ts, ingest_ts, price_scaled, volume, bids_price, bids_vol, asks_price, asks_vol, seq_no"


def run(binary, path, sql):
    result = subprocess.run(
        [binary, "--path", str(path), "--multiquery", "--query", sql],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip())
    return result.stdout.strip()


def migrate(binary, path, include_new):
    statements = []
    for migration in sorted(Path(MIGRATIONS_DIR).glob("*.sql")):
        if migration.name == NEW_MIGRATION and not include_new:
            continue
        statements.extend(statement + ";" for statement in _extract_up_statements(migration.read_text()))
    run(binary, path, "\n".join(statements))


def settings_clause(token, drop=(), extra=None):
    settings = {key: value for key, value in dedup_settings(token).items() if key not in drop}
    settings.update(extra or {})
    return ", ".join(
        f"{key}='{value}'" if isinstance(value, str) else f"{key}={value}" for key, value in settings.items()
    )


def insert_orders(binary, path, token, ids, extra=None):
    now = timebase.now_ns()
    values = ", ".join(f"('{name}', 's', 'TMF', 'Buy', 1001500, 1, 'NEW', {now}, 5)" for name in ids)
    clause = settings_clause(token, extra=extra)
    run(binary, path, f"INSERT INTO hft.orders ({ORDER_COLUMNS}) SETTINGS {clause} VALUES {values}")


def insert_ticks(binary, path, token, symbol, count, drop=()):
    now = timebase.now_ns()
    values = ", ".join(
        f"('{symbol}', 'TAIFEX', 'Tick', {now + index}, {now + index}, 1001500, 1, [], [], [], [], {index})"
        for index in range(count)
    )
    clause = settings_clause(token, drop=drop)
    run(binary, path, f"INSERT INTO hft.market_data ({TICK_COLUMNS}) SETTINGS {clause} VALUES {values}")


def scalar(binary, path, query):
    return int(run(binary, path, query))


def measure(binary, workdir):
    results = []

    def record(name, expected, observed):
        results.append((name, expected, observed))

    unmigrated = Path(workdir) / "unmigrated"
    migrate(binary, unmigrated, include_new=False)
    token = dedup_token("hft.orders", "probe-unmigrated")
    for _ in range(2):
        insert_orders(binary, unmigrated, token, ["a", "b"])
    record(
        "unmigrated table ignores token, rows after 2 sends of 2 rows",
        4,
        scalar(binary, unmigrated, "SELECT count() FROM hft.orders"),
    )

    migrated = Path(workdir) / "migrated"
    migrate(binary, migrated, include_new=True)
    token = dedup_token("hft.orders", "probe-migrated")
    for _ in range(2):
        insert_orders(binary, migrated, token, ["a", "b"])
    record(
        "migrated table drops resend across processes, rows after 2 sends of 2 rows",
        2,
        scalar(binary, migrated, "SELECT count() FROM hft.orders"),
    )

    insert_orders(binary, migrated, token, ["x", "y", "z"])
    record(
        "same token with different rows is dropped, rows after third send",
        2,
        scalar(binary, migrated, "SELECT count() FROM hft.orders"),
    )

    split = {"max_insert_block_size": 1, "min_insert_block_size_rows": 1, "min_insert_block_size_bytes": 1}
    token = dedup_token("hft.orders", "probe-blocks")
    insert_orders(binary, migrated, token, ["p"], extra=split)
    insert_orders(binary, migrated, token, ["p", "q"], extra=split)
    record(
        "block 0 committed before crash, full resend stores the remaining block, rows for probe-blocks",
        2,
        scalar(binary, migrated, "SELECT count() FROM hft.orders WHERE order_id IN ('p', 'q')"),
    )

    token = dedup_token("hft.market_data", "probe-view-on")
    for _ in range(2):
        insert_ticks(binary, migrated, token, "VIEWON", 3)
    record(
        "view target with all loader settings, tick_count after 2 sends of 3 ticks",
        3,
        scalar(binary, migrated, "SELECT countMerge(tick_count_state) FROM hft.ohlcv_1m_state WHERE symbol = 'VIEWON'"),
    )

    token = dedup_token("hft.market_data", "probe-view-off")
    for _ in range(2):
        insert_ticks(
            binary, migrated, token, "VIEWOFF", 3, drop=("deduplicate_blocks_in_dependent_materialized_views",)
        )
    record(
        "view target without the dependent view setting double counts, tick_count after 2 sends of 3 ticks",
        6,
        scalar(
            binary, migrated, "SELECT countMerge(tick_count_state) FROM hft.ohlcv_1m_state WHERE symbol = 'VIEWOFF'"
        ),
    )
    record(
        "source table of that insert stores the ticks once",
        3,
        scalar(binary, migrated, "SELECT count() FROM hft.market_data WHERE symbol = 'VIEWOFF'"),
    )

    bounded = Path(workdir) / "bounded"
    run(
        binary,
        bounded,
        "CREATE DATABASE IF NOT EXISTS b;"
        "CREATE TABLE b.t (a Int64) ENGINE = MergeTree() ORDER BY a SETTINGS non_replicated_deduplication_window = 2",
    )
    for name in ["a", "b", "c", "d", "a"]:
        run(binary, bounded, f"INSERT INTO b.t SETTINGS insert_deduplication_token='{name}', async_insert=0 VALUES (1)")
    record(
        "window of 2 blocks: token a resent after 3 other blocks is admitted again, rows",
        5,
        scalar(binary, bounded, "SELECT count() FROM b.t"),
    )
    partitioned = Path(workdir) / "partitioned"
    run(
        binary,
        partitioned,
        "CREATE DATABASE IF NOT EXISTS b;"
        "CREATE TABLE b.t (a Int64, p Int64) ENGINE = MergeTree() PARTITION BY p ORDER BY a "
        "SETTINGS non_replicated_deduplication_window = 10000",
    )
    for partition in (1, 2):
        run(binary, partitioned, f"INSERT INTO b.t SETTINGS {settings_clause('same-token')} VALUES (1,{partition})")
    record(
        "same token in different partitions is admitted twice, rows",
        2,
        scalar(binary, partitioned, "SELECT count() FROM b.t"),
    )

    source_ts = timebase.now_ns() + 7 * 86_400_000_000_000
    token = dedup_token("hft.market_data", "probe-stable-partition")
    row = {
        "symbol": "STABLE",
        "type": "Tick",
        "exch_ts": source_ts,
        "ingest_ts": source_ts - 3 * 86_400_000_000_000,
        "price_scaled": 1001500,
    }
    context = replay_content_hash.set("probe-stable-partition")
    try:
        for clock in (source_ts - 2 * 86_400_000_000_000, source_ts - 86_400_000_000_000):
            with (
                patch.object(_loader_batch, "_TS_MAX_FUTURE_NS", 1),
                patch.object(_loader_batch.timebase, "now_ns", return_value=clock),
            ):
                cols, data = _loader_batch.format_market_data([row])
            formatted = dict(zip(cols, data[0], strict=True))
            values = ", ".join(repr(formatted[name.strip()]) for name in TICK_COLUMNS.split(","))
            run(
                binary,
                migrated,
                f"INSERT INTO hft.market_data ({TICK_COLUMNS}) SETTINGS {settings_clause(token)} VALUES ({values})",
            )
    finally:
        replay_content_hash.reset(context)
    record(
        "replay preserves persisted partition across different restart clocks, rows",
        1,
        scalar(binary, migrated, "SELECT count() FROM hft.market_data WHERE symbol = 'STABLE'"),
    )
    return results


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", default="clickhouse-local")
    parser.add_argument("--directory", default="/tmp")
    args = parser.parse_args()
    binary = shutil.which(args.binary)
    if binary is None:
        parser.error(f"{args.binary} not found")
    version = subprocess.run([binary, "--version"], capture_output=True, text=True, check=False).stdout.strip()
    print(version)
    with tempfile.TemporaryDirectory(dir=args.directory, prefix="unit09-dedup-") as workdir:
        results = measure(binary, workdir)
    mismatches = 0
    for name, expected, observed in results:
        status = "ok" if expected == observed else "MISMATCH"
        mismatches += expected != observed
        print(f"{status}: {name}: expected {expected}, observed {observed}")
    print(f"{len(results)} measurements, {mismatches} mismatches")
    sys.exit(1 if mismatches else 0)


if __name__ == "__main__":
    main()
