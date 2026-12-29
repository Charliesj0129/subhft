#!/usr/bin/env python3
"""ClickHouse throughput of the real hft.market_data schema, in a container of its own.

    up        start the container (6 GiB, localhost only), apply the repo migrations, generate Native blocks
    load-day  insert a captured day (parquet, reader column names) so real days can be queried too
    insert    acknowledged and durable insert rate of the generated rows, content checked against the generator
    scan      uncompressed bytes per second of a full column scan, from page cache and with direct I/O
    queries   latency of the research queries over varied symbols and windows
    audit     the data-quality audit, per-query and one-scan, over one range, with their report digests
    down      remove this container and its volume

The generated rows are one exchange day over 300 contracts with five book levels and 14% trades. Run every
measurement under the shared bench lock.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import http.client
import json
import os
import queue
import random
import subprocess
import sys
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import clickhouse_connect
import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

IMAGE = "clickhouse/clickhouse-server:25.12.3"
MIGRATIONS = ROOT / "src" / "hft_platform" / "migrations" / "clickhouse"
TABLE = "hft.market_data"
LABEL = "hft.t3-clickhouse-bench"
GENERATED_DAY = "2026-12-14"
PART_ROWS = 2_000_000
FIRST_NS = 1_797_209_100 * 1_000_000_000
SPAN_NS = 68_400 * 1_000_000_000
FSYNC_SETTING = "MODIFY SETTING fsync_after_insert = {0}, fsync_part_directory = {0}"
GENERATOR = """
SELECT
    multiIf(s < 40, concat('TMF', char(65 + s % 12), toString(6 + intDiv(s, 12) % 2)),
            s < 80, concat('TXF', char(65 + s % 12), toString(6 + intDiv(s, 12) % 2)),
            concat('TXO', leftPad(toString(20000 + 100 * (s - 80)), 5, '0'), char(65 + s % 24), '7')) AS symbol,
    'TAIFEX' AS exchange, if(tick, 'Tick', 'BidAsk') AS type,
    toInt64({first}) + toInt64(intDiv((number * {parts} + {part}) * {span_us}, {rows} * {parts})) * 1000 AS exch_ts,
    exch_ts + 2000000 + h % 9000000 AS ingest_ts,
    if(tick, px, 0) AS price_scaled, if(tick, toInt64(1 + h2 % 7), 0) AS volume,
    if(tick, [], arrayMap(i -> px - i * 1000000, range(5))) AS bids_price,
    if(tick, [], arrayMap(i -> toInt64(1 + bitShiftRight(h2, i * 7) % 60), range(5))) AS bids_vol,
    if(tick, [], arrayMap(i -> px + (1 + i) * 1000000, range(5))) AS asks_price,
    if(tick, [], arrayMap(i -> toInt64(1 + bitShiftRight(h2, 8 + i * 7) % 60), range(5))) AS asks_vol,
    toUInt64(number * {parts} + {part}) AS seq_no, toInt8(if(tick, toInt8(h2 % 3) - 1, 0)) AS trade_direction,
    if(s < 80, 'future', 'option') AS instrument_type, 'TX' AS underlying,
    if(s < 80, 0, toInt64(20000 + 100 * (s - 80)) * 10000) AS strike_scaled,
    if(s < 80, '', 'C') AS option_right, toDate('2027-01-20') AS expiry
FROM (
    SELECT number, cityHash64(number, {part}, 1797209100) AS h, cityHash64(h) AS h2,
           toInt64(if(h % 10 < 4, h2 % 6, h2 % 300)) AS s, (bitShiftRight(h, 20) % 100) < 14 AS tick,
           toInt64(23000 + s * 7 + toInt64(200 * sin(number / 200000.)) + toInt64(bitShiftRight(h, 40) % 9))
               * 1000000 AS px
    FROM numbers({rows})
)
"""
DIGEST = """count() AS n, sum(cityHash64(toString(symbol), type, exch_ts, ingest_ts, price_scaled, volume, bids_price,
    bids_vol, asks_price, asks_vol, seq_no, trade_direction, strike_scaled)) AS digest"""


class Server:
    """The bench container: HTTP on localhost, docker by name. Refuses the owner's container name."""

    def __init__(self, name: str, port: int) -> None:
        if not name.startswith("t3-"):
            raise SystemExit(f"refusing container name {name!r}: bench containers start with 't3-'")
        self.name, self.port = name, port

    def owned(self) -> bool:
        """Whether this tool started the container; only then may ``down`` remove it."""
        found = _docker("inspect", "--format", "{{json .Config.Labels}}", self.name, check=False).stdout.decode()
        return LABEL in found

    def client(self) -> Any:
        return clickhouse_connect.get_client(
            host="127.0.0.1", port=self.port, username="default", autogenerate_session_id=False
        )

    def run(self, sql: str) -> list[tuple[Any, ...]]:
        return [tuple(r) for r in self.client().query(sql).result_rows]

    def do(self, sql: str) -> None:
        self.client().command(sql)


def _docker(*args: str, **options: Any) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["docker", *args], check=options.pop("check", True), capture_output=True, **options)


def _load() -> float:
    return round(os.getloadavg()[0], 1)


def _report(**fields: Any) -> None:
    print(json.dumps({**fields, "uptime_load": [round(x, 1) for x in os.getloadavg()]}), flush=True)


def _block(work: Path, part: int) -> Path:
    return work / f"part{part}.chnative"


def _generator(part: int, parts: int) -> str:
    return GENERATOR.format(part=part, parts=parts, rows=PART_ROWS, first=FIRST_NS, span_us=SPAN_NS // 1000)


def up(server: Server, args: argparse.Namespace) -> None:
    _docker("volume", "create", server.name)
    _docker(
        "run", "-d", "--name", server.name, "--label", LABEL, "--memory", "6g", "-e", "CLICKHOUSE_SKIP_USER_SETUP=1",
        "-p", f"127.0.0.1:{server.port}:8123", "-v", f"{server.name}:/var/lib/clickhouse", IMAGE,
    )  # fmt: skip
    for _ in range(60):
        time.sleep(1)
        if _docker("exec", server.name, "clickhouse-client", "-q", "SELECT 1", check=False).returncode == 0:
            break
    for path in sorted(MIGRATIONS.glob("*.sql")):
        command = ["exec", "-i", server.name, "clickhouse-client", "--multiquery"]
        done = _docker(*command, input=path.read_bytes(), check=False)
        if done.returncode:
            print(f"migration {path.name} failed: {done.stderr.decode()[:200]}", flush=True)
    if (
        "TTL"
        in server.run("SELECT create_table_query FROM system.tables WHERE database = 'hft' AND name = 'market_data'")[
            0
        ][0]
    ):
        server.do("ALTER TABLE hft.market_data REMOVE TTL")
    args.work.mkdir(parents=True, exist_ok=True)
    for part in range(args.parts):
        _write_block(server, part, args.parts, _block(args.work, part))
    size = sum(_block(args.work, p).stat().st_size for p in range(args.parts))
    _report(step="up", rows=args.parts * PART_ROWS, compressed_bytes_per_row=round(size / args.parts / PART_ROWS, 1))


def _write_block(server: Server, part: int, parts: int, path: Path) -> None:
    query = urlencode({"compress": 1, "network_compression_method": "lz4", "max_threads": 4, "max_block_size": 65_536})
    connection = http.client.HTTPConnection("127.0.0.1", server.port)
    connection.request("POST", f"/?{query}", body=f"{_generator(part, parts)} FORMAT Native")
    response = connection.getresponse()
    if response.status != 200:
        raise SystemExit(response.read()[:400].decode(errors="replace"))
    with path.open("wb") as out:
        while chunk := response.read(1 << 20):
            out.write(chunk)


def load_day(server: Server, args: argparse.Namespace) -> None:
    import pyarrow.parquet as pq

    table = pq.read_table(args.parquet)
    table = table.rename_columns(["ingest_ts" if c == "local_ts" else c for c in table.column_names])
    symbol = args.parquet.name.split("_")[0]
    table = table.append_column("symbol", [[symbol] * len(table)]).append_column("exchange", [["TAIFEX"] * len(table)])
    server.client().insert_arrow(TABLE, table)
    _report(step="load-day", symbol=symbol, rows=len(table))


def _clear(server: Server) -> None:
    found = server.run(
        "SELECT DISTINCT partition FROM system.parts WHERE active AND table = 'market_data' AND partition >= '20261214'"
    )
    for (partition,) in found:
        server.do(f"ALTER TABLE hft.market_data DROP PARTITION {partition} SETTINGS max_partition_size_to_drop = 0")
    server.do("ALTER TABLE hft.market_data MODIFY SETTING non_replicated_deduplication_window = 0")
    server.do("ALTER TABLE hft.market_data MODIFY SETTING non_replicated_deduplication_window = 10000")


def _settle(server: Server) -> float:
    """Seconds until no merge has been running for three seconds."""
    start = quiet_since = time.perf_counter()
    while time.perf_counter() - quiet_since < 3:
        if server.run("SELECT count() FROM system.merges WHERE database = 'hft'")[0][0]:
            quiet_since = time.perf_counter()
        time.sleep(0.2)
    return quiet_since - start


def _insert_all(server: Server, work: Path, parts: int, connections: int) -> float:
    waiting: queue.SimpleQueue[int] = queue.SimpleQueue()
    for part in range(parts):
        waiting.put(part)
    errors: list[str] = []
    query = urlencode({
        "decompress": 1, "wait_end_of_query": 1, "min_insert_block_size_rows": 262_144, "min_insert_block_size_bytes": 0,
        "query": "INSERT INTO hft.market_data FORMAT Native",
    })  # fmt: skip

    def _send() -> None:
        while not errors:
            try:
                path = _block(work, waiting.get_nowait())
            except queue.Empty:
                return
            connection = http.client.HTTPConnection("127.0.0.1", server.port)
            with path.open("rb") as body:
                connection.request(
                    "POST", f"/?{query}", body=body, headers={"Content-Length": str(path.stat().st_size)}
                )
                response = connection.getresponse()
                text = response.read()
            if response.status != 200:
                errors.append(text[:300].decode(errors="replace"))

    threads = [threading.Thread(target=_send) for _ in range(connections)]
    start = time.perf_counter()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    wall = time.perf_counter() - start
    if errors:
        raise SystemExit(errors[0])
    return wall


def insert(server: Server, args: argparse.Namespace) -> None:
    expected_rows, expected_digest = 0, 0
    for part in range(args.parts):
        rows, digest = server.run(f"SELECT {DIGEST} FROM ({_generator(part, args.parts)})")[0]  # nosec B608
        expected_rows, expected_digest = expected_rows + rows, (expected_digest + digest) % 2**64
    fsync = int(args.fsync)
    for table in (TABLE, "hft.ohlcv_1m_state"):
        server.do(f"ALTER TABLE {table} {FSYNC_SETTING.format(fsync)}")
    try:
        for run in range(args.runs):
            _clear(server)
            load = _load()
            wall = _insert_all(server, args.work, args.parts, args.connections)
            settle = _settle(server)
            rows, digest = server.run(
                f"SELECT {DIGEST} FROM hft.market_data WHERE ingest_ts >= 1797177600000000000"  # nosec B608
            )[0]
            _report(
                step="insert", run=run + 1, load_before=load, connections=args.connections, fsync=bool(fsync), rows=rows,
                content_matches=(rows, digest) == (expected_rows, expected_digest),
                ack_s=round(wall, 2), ack_m_rows_s=round(rows / wall / 1e6, 3),
                settled_s=round(wall + settle, 2), settled_m_rows_s=round(rows / (wall + settle) / 1e6, 3),
            )  # fmt: skip
    finally:
        for table in (TABLE, "hft.ohlcv_1m_state"):
            server.do(f"ALTER TABLE {table} {FSYNC_SETTING.format(0)}")


SCAN = """SELECT count(), sum(cityHash64(symbol, exchange, type, exch_ts, ingest_ts, price_scaled, volume, seq_no,
    trade_direction)), sum(arraySum(bids_price)), sum(arraySum(bids_vol)), sum(arraySum(asks_price)),
    sum(arraySum(asks_vol)) FROM hft.market_data WHERE toYYYYMMDD(toDateTime(ingest_ts / 1000000000)) >= 20261214"""
SCAN_LIGHT = """SELECT count(), max(length(symbol)), max(length(exchange)), max(length(type)), max(exch_ts), max(ingest_ts),
    max(price_scaled), max(volume), max(seq_no), max(trade_direction), max(length(bids_price)), max(bids_price[1]),
    max(bids_vol[1]), max(asks_price[1]), max(asks_vol[1]) FROM hft.market_data WHERE toYYYYMMDD(toDateTime(ingest_ts / 1000000000)) >= 20261214"""


def scan(server: Server, args: argparse.Namespace) -> None:
    for label, sql in (
        ("all columns, every value hashed or summed", SCAN),
        ("all columns, first level aggregated", SCAN_LIGHT),
    ):
        for direct in (0, 1):
            settings = {"max_threads": args.threads, "min_bytes_to_use_direct_io": direct, "use_uncompressed_cache": 0}
            client = server.client()
            client.query(sql, settings={**settings, "min_bytes_to_use_direct_io": 0})
            for run in range(args.runs):
                load, start = _load(), time.perf_counter()
                result = client.query(sql, settings=settings)
                wall = time.perf_counter() - start
                rows, read = result.result_rows[0][0], int(result.summary["read_bytes"])
                _report(
                    step="scan", work=label, source="direct I/O" if direct else "page cache", run=run + 1, load_before=load,
                    threads=args.threads, rows=rows, bytes_per_row=round(read / rows, 1), wall_s=round(wall, 3),
                    gb_s=round(read / wall / 1e9, 2), m_rows_s=round(rows / wall / 1e6, 1),
                )  # fmt: skip


def _research_queries(server: Server, rng: random.Random) -> dict[str, Callable[[], tuple[str, dict[str, Any]]]]:
    """Query makers drawing a symbol in proportion to its rows, and a window inside its recorded span."""
    from research.data_pipeline import reader

    spans = server.run(
        "SELECT symbol, toDate(fromUnixTimestamp64Nano(exch_ts), 'Asia/Taipei') AS d, count(), min(exch_ts), max(exch_ts)"
        " FROM hft.market_data GROUP BY symbol, d HAVING count() > 1000"
    )
    weights = [span[2] for span in spans]
    minute = 60 * 10**9

    def _window(length_ns: int | None) -> dict[str, Any]:
        symbol, _, _, first, last = rng.choices(spans, weights)[0]
        if length_ns is None:
            return {"symbol": symbol, "start_ns": first, "end_ns": last + 1}
        start = rng.randrange(first, max(first + 1, last - length_ns))
        return {"symbol": symbol, "start_ns": start, "end_ns": start + length_ns}

    slots = reader._SLOTS_SQL.format(match="symbol = %(symbol)s AND exch_ts >= 0")
    bars = (
        "SELECT * FROM hft.ohlcv_1m WHERE symbol = %(symbol)s AND bucket >= toDateTime(intDiv(%(start_ns)s, 1000000000))"
        " AND bucket < toDateTime(intDiv(%(end_ns)s, 1000000000)) ORDER BY bucket"
    )
    spread = (
        "SELECT intDiv(exch_ts, 60000000000) AS m, avg(asks_price[1] - bids_price[1]), avg(arraySum(bids_vol)), count()"
        " FROM hft.market_data WHERE symbol = %(symbol)s AND exch_ts >= %(start_ns)s AND exch_ts < %(end_ns)s"
        " AND type = 'BidAsk' GROUP BY m ORDER BY m"
    )
    as_of = (
        "SELECT * FROM hft.market_data WHERE symbol = %(symbol)s AND exch_ts <= %(start_ns)s AND exch_ts > %(start_ns)s - 60000000000"
        " AND type = 'BidAsk' ORDER BY exch_ts DESC LIMIT 1"
    )
    return {
        "reader window, 5 min": lambda: (reader._WINDOW_SQL, _window(5 * minute)),
        "reader window, 1 h": lambda: (reader._WINDOW_SQL, _window(60 * minute)),
        "reader window, whole day": lambda: (reader._WINDOW_SQL, _window(None)),
        "reader trading-day slots": lambda: (slots, {**_window(None), "tz": "Asia/Taipei", "split_minute": 870}),
        "1-min bars, day": lambda: (bars, _window(None)),
        "spread and depth by minute, day": lambda: (spread, _window(None)),
        "quote as of a time": lambda: (as_of, _window(minute)),
    }


def queries(server: Server, args: argparse.Namespace) -> None:
    from research.data_pipeline import reader

    client = server.client()
    for run in range(args.runs):
        makers = _research_queries(server, random.Random(run))
        walls: dict[str, list[float]] = defaultdict(list)
        rows: dict[str, int] = defaultdict(int)
        load, names = _load(), list(makers)
        order = names * args.samples
        random.Random(run).shuffle(order)
        for name in order:
            sql, parameters = makers[name]()
            start = time.perf_counter()
            table = client.query_arrow(sql, parameters=parameters, settings=reader.QUERY_SETTINGS)
            walls[name].append((time.perf_counter() - start) * 1e3)
            rows[name] += table.num_rows
        pooled = [w for values in walls.values() for w in values]
        for name, values in [*walls.items(), ("all seven, equal shares", pooled)]:
            p50, p95, p99 = np.percentile(values, [50, 95, 99])
            _report(
                step="queries", run=run + 1, load_before=load, query=name, n=len(values), p50_ms=round(p50, 1),
                p95_ms=round(p95, 1), p99_ms=round(p99, 1), max_ms=round(max(values), 1),
                rows_per_query=rows[name] // len(values) if name in rows else None,
            )  # fmt: skip


def audit(server: Server, args: argparse.Namespace) -> None:
    from research.data_pipeline import quality
    from research.data_pipeline.quality_scan import SingleScanClient

    raw = server.client()
    forms = {"per-query": ["per query"], "one-scan": ["one scan"], "both": ["per query", "one scan"]}[args.form]
    for run in range(args.runs):
        for name in forms:
            client = raw if name == "per query" else SingleScanClient(raw, max_threads=args.threads)
            load, start = _load(), time.perf_counter()
            report = quality.run_audit(client, date_from=args.date_from, date_to=args.date_to, use_calendar=False)
            wall = time.perf_counter() - start
            payload = {k: v for k, v in report.to_payload().items() if k not in ("generated_at", "report_sha256")}
            digest = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
            end = dt.date.fromisoformat(args.date_to) + dt.timedelta(days=1)
            rows = raw.query(
                "SELECT count() FROM hft.market_data WHERE toDate(fromUnixTimestamp64Nano(ingest_ts), 'Asia/Taipei')"
                " BETWEEN toDate(%(first)s) AND toDate(%(last)s)",
                parameters={"first": args.date_from, "last": args.date_to},
            ).result_rows[0][0]
            _report(
                step="audit", form=name, run=run + 1, load_before=load, days=[args.date_from, end.isoformat()], rows=rows,
                threads=quality.QUERY_SETTINGS["max_threads"] if name == "per query" else args.threads,
                wall_s=round(wall, 2), m_rows_s=round(rows / wall / 1e6, 2), report_digest=digest[:16],
            )  # fmt: skip


def down(server: Server, args: argparse.Namespace) -> None:
    if not server.owned():
        raise SystemExit(f"{server.name!r} was not started by this tool; leaving it alone")
    _docker("rm", "-f", server.name)
    _docker("volume", "rm", server.name)
    for part in range(args.parts):
        _block(args.work, part).unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--name", default="t3-ck-bench")
    parser.add_argument("--port", type=int, default=18_123)
    parser.add_argument(
        "--work", type=Path, required=True, help="scratch directory for the generated blocks (170 MB each)"
    )
    parser.add_argument("--parts", type=int, default=20, help="blocks of 2,000,000 rows")
    parser.add_argument("--runs", type=int, default=3)
    steps = parser.add_subparsers(dest="step", required=True)
    steps.add_parser("up").set_defaults(run_step=up)
    day = steps.add_parser("load-day")
    day.add_argument("--parquet", type=Path, required=True, help="SYMBOL_DATE.parquet")
    day.set_defaults(run_step=load_day)
    inserting = steps.add_parser("insert")
    inserting.add_argument("--connections", type=int, default=4)
    inserting.add_argument("--fsync", action="store_true", help="fsync every inserted part and its directory")
    inserting.set_defaults(run_step=insert)
    scanning = steps.add_parser("scan")
    scanning.add_argument("--threads", type=int, default=16)
    scanning.set_defaults(run_step=scan)
    asking = steps.add_parser("queries")
    asking.add_argument("--samples", type=int, default=300, help="calls per query class and run")
    asking.set_defaults(run_step=queries)
    auditing = steps.add_parser("audit")
    auditing.add_argument("--threads", type=int, default=2)
    auditing.add_argument("--form", choices=("both", "per-query", "one-scan"), default="both")
    auditing.add_argument("--date-from", default=GENERATED_DAY)
    auditing.add_argument("--date-to", default="2026-12-15")
    auditing.set_defaults(run_step=audit)
    steps.add_parser("down").set_defaults(run_step=down)
    args = parser.parse_args()
    args.run_step(Server(args.name, args.port), args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
