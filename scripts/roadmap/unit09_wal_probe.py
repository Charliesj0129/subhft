"""Measure a single local WAL write/replay, excluding queue and ClickHouse."""

import argparse
import os
import tempfile
import threading
import time
from types import SimpleNamespace

from hft_platform.recorder._loader_wal import process_single_file
from hft_platform.recorder.wal import WALWriter


class Claim:
    def try_claim(self, _name):
        return True

    def release_claim(self, _name):
        pass


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--rows", type=int, default=100_000)
    parser.add_argument("--directory", default="/tmp")
    args = parser.parse_args()
    if args.rows < 1:
        parser.error("--rows must be positive")

    rows = [{"sequence": i, "price_scaled": 10000 + i} for i in range(args.rows)]
    with tempfile.TemporaryDirectory(dir=args.directory, prefix="unit09-wal-") as directory:
        archive = os.path.join(directory, "archive")
        os.mkdir(archive)
        path = os.path.join(directory, "orders_123.jsonl")
        writer = WALWriter(directory)
        writer._metrics = None
        start = time.perf_counter()
        writer._write_sync_atomic(path, rows)
        write_seconds = time.perf_counter() - start
        seen: list = []

        def insert(table, batch, _name):
            if table != "orders":
                return False
            seen.extend(batch)
            return True

        svc = SimpleNamespace(
            _claim_registry=Claim(),
            _strict_order=False,
            _insert_with_dedup=insert,
            _manifest_enabled=False,
            _loader_stats_lock=threading.Lock(),
            _last_processed_ts=0,
            _processed_files_total=0,
            archive_dir=archive,
        )
        start = time.perf_counter()
        ok = process_single_file(svc, path, force=True)
        replay_seconds = time.perf_counter() - start
        mismatches = abs(len(seen) - args.rows)
        mismatches += sum(row != {"sequence": i, "price_scaled": 10000 + i} for i, row in enumerate(seen))
        print(
            f"rows={args.rows} processed={ok} mismatches={mismatches} "
            f"wal_write_rows_s={args.rows / write_seconds:.0f} "
            f"local_replay_rows_s={args.rows / replay_seconds:.0f}"
        )
        if not ok or mismatches:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
