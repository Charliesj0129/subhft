"""Compare both WAL formats on batches of real recorder rows, one thread, real fsyncs.

Write: ``WALBatchWriter._write_batch_sync`` on lists of mapped row dicts, so the cost of
converting Python objects is included and the service's event loop is not. Replay: the
real loader with one thread and a client that only counts, so ClickHouse's insert is
excluded; for JSON it includes building the row lists the driver would receive.
"""

import argparse
import os
import shutil
import tempfile
import time
from pathlib import Path

from t3_wal_data import emit, market_columns, quiet_logs

from hft_platform.recorder.loader import WALLoaderService
from hft_platform.recorder.wal import WALBatchWriter
from hft_platform.recorder.wal_segment import rows_from_columns


class CountingClient:
    def __init__(self) -> None:
        self.rows = 0

    def command(self, _query, parameters):
        return 0

    def insert(self, table, data, column_names, settings=None):
        self.rows += len(data) if table == "hft.market_data" else 0

    def raw_insert(self, _table, _names, payload, fmt, settings):
        reader = memoryview(payload)
        count = shift = 0
        for byte in reader[1:6]:
            count |= (byte & 127) << shift
            shift += 7
            if byte < 128:
                break
        self.rows += count


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", required=True)
    parser.add_argument("--rows", type=int, default=400_000)
    parser.add_argument("--batch-rows", type=int, default=50_000)
    args = parser.parse_args()
    quiet_logs()
    rows = rows_from_columns(market_columns(args.rows, 3))
    batches = [rows[start : start + args.batch_rows] for start in range(0, args.rows, args.batch_rows)]
    for name, switch in (("json", "0"), ("binary", "1")):
        os.environ["HFT_WAL_BINARY_MARKET_DATA"] = switch
        root = Path(tempfile.mkdtemp(dir=args.directory, prefix="t3-rows-"))
        try:
            writer = WALBatchWriter(str(root))
            start = time.perf_counter()
            for batch in batches:
                writer._write_batch_sync({"market_data": batch}, 0)
            write_seconds = time.perf_counter() - start
            writer.stop()
            size = sum(path.stat().st_size for path in root.glob("batch_*"))
            (root / "archive").mkdir()
            loader = WALLoaderService(str(root), str(root / "archive"))
            loader._loader_concurrency = 1
            client = loader.ch_client = CountingClient()
            start = time.perf_counter()
            loader.process_files(force=True)
            replay_seconds = time.perf_counter() - start
        finally:
            shutil.rmtree(root)
        emit(
            format=name,
            rows=args.rows,
            batch_rows=args.batch_rows,
            bytes_per_row=round(size / args.rows, 1),
            write_rows_s=round(args.rows / write_seconds),
            replay_rows_s=round(args.rows / replay_seconds),
            replayed_rows=client.rows,
        )
        if client.rows != args.rows:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
