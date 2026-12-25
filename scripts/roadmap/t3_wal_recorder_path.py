"""Measure the recorder service from queue put to durable file, on mapped rows.

One process runs the real ``RecorderService`` in WAL-first mode on one event loop. The
clock starts before the first ``queue.put`` and stops when every row is published and
both fsyncs returned. Building the row dicts is excluded unless ``--map-events`` adds the
real mapper to the producer; broker decoding is always excluded.
Every row on disk is read back and compared, in order, with the row that was queued.
"""

import argparse
import asyncio
import json
import os
import shutil
import tempfile
import time
from datetime import date
from pathlib import Path

import numpy as np
from t3_wal_data import emit, market_columns, quiet_logs


def as_events(rows):
    from hft_platform.events import BidAskEvent, MetaData, TickEvent

    events = []
    for row in rows:
        meta = MetaData(seq=row["seq_no"], source_ts=row["exch_ts"], local_ts=row["ingest_ts"], topic="")
        if row["type"] == "Tick":
            events.append(
                TickEvent(meta=meta, symbol=row["symbol"], price=row["price_scaled"] // 100, volume=row["volume"])
            )
            continue
        sides = [
            np.array(list(zip((p // 100 for p in row[price]), row[vol], strict=True)), dtype=np.int64).reshape(-1, 2)
            for price, vol in (("bids_price", "bids_vol"), ("asks_price", "asks_vol"))
        ]
        events.append(BidAskEvent(meta=meta, symbol=row["symbol"], bids=sides[0], asks=sides[1]))
    return events


async def record(rows, events, batch_rows):
    from hft_platform.recorder.mapper import map_event_to_record
    from hft_platform.recorder.worker import RecorderService

    queue: asyncio.Queue = asyncio.Queue(maxsize=65_536)
    service = RecorderService(queue)
    task = asyncio.create_task(service.run())
    await queue.put({"topic": "market_data", "data": []})
    await queue.join()
    metadata = codec = None
    if events is not None:
        from hft_platform.core.pricing import PriceCodec, SymbolMetadataPriceScaleProvider
        from hft_platform.feed_adapter.normalizer import SymbolMetadata

        metadata = SymbolMetadata()
        codec = PriceCodec(SymbolMetadataPriceScaleProvider(metadata))
    start = time.perf_counter()
    if events is None:
        for row in rows:
            await queue.put({"topic": "market_data", "data": row})
    else:
        for index, event in enumerate(events):
            topic, row = map_event_to_record(event, metadata, codec)
            rows[index] = row
            await queue.put({"topic": topic, "data": row})
    await queue.join()
    durable = await service._wal_first_writer.flush()
    elapsed = time.perf_counter() - start
    service._wal_first_writer._wal.stop()
    service._wal_first_writer._disk.stop()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    return elapsed, durable


def read_back(root: Path):
    from hft_platform.recorder.wal_segment import decode_segment, rows_from_columns

    size, rows = 0, []
    for path in sorted(root.glob("batch_*"), key=lambda path: int(path.name.split("_")[1])):
        blob = path.read_bytes()
        size += len(blob)
        if path.suffix == ".walb":
            rows.extend(rows_from_columns(decode_segment(blob)))
        else:
            rows.extend(row for row in map(json.loads, blob.splitlines()) if "__wal_table__" not in row)
    return size, rows


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", required=True)
    parser.add_argument("--rows", type=int, default=1_000_000)
    parser.add_argument("--batch-rows", type=int, default=5000)
    parser.add_argument("--format", choices=("json", "binary"), required=True)
    parser.add_argument("--map-events", action="store_true")
    args = parser.parse_args()
    root = Path(tempfile.mkdtemp(dir=args.directory, prefix="t3-path-"))
    os.environ.update(
        HFT_RECORDER_MODE="wal_first",
        HFT_CLICKHOUSE_ENABLED="0",
        HFT_WAL_DIR=str(root),
        HFT_WAL_BATCH_MAX_ROWS=str(args.batch_rows),
        HFT_WAL_BINARY_MARKET_DATA="1" if args.format == "binary" else "0",
    )
    quiet_logs()
    from hft_platform.recorder.wal_segment import rows_from_columns

    try:
        rows = rows_from_columns(market_columns(args.rows, 5))
        for row in rows:
            row["expiry"] = date.fromisoformat(row["expiry"])
            if row["type"] != "Tick":
                del row["trade_direction"]
        events = as_events(rows) if args.map_events else None
        elapsed, durable = asyncio.run(record(rows, events, args.batch_rows))
        size, stored = read_back(root)
        wrong = abs(len(stored) - len(rows))
        for expected, actual in zip(rows, stored, strict=False):
            wanted = {"trade_direction": 0, **expected, "expiry": expected["expiry"].isoformat()}
            wrong += {"trade_direction": 0, **actual} != wanted
        emit(
            format=args.format,
            mapped=args.map_events,
            rows=args.rows,
            batch_rows=args.batch_rows,
            files=len(list(root.glob("batch_*"))),
            bytes_per_row=round(size / args.rows, 1),
            seconds=round(elapsed, 3),
            rows_s=round(args.rows / elapsed),
            wrong_rows=wrong,
        )
        if wrong or not durable:
            raise SystemExit(1)
    finally:
        shutil.rmtree(root)


if __name__ == "__main__":
    main()
