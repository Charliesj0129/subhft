"""Measure durable segment writes and their replay through the real loader.

Write: generated columns in memory -> encode -> checksum -> file fsync -> link ->
directory fsync, using the writer method the recorder service calls. It excludes
turning Python events into columns; ``t3_wal_recorder_path.py`` measures that.
The service holds one lock around this call, so it writes with one thread.

Replay: ``WALLoaderService.process_files`` over the written files, whose pages are
dropped from the cache first: claim, read, verify, decode, build the ClickHouse block,
deduplication lookup, insert, marker, archive with fsync. Both start after an untimed
warm-up that loads the compiled kernels. The client is a stand-in that
keeps the block it is given, so ClickHouse's own insert time is excluded. After the
clock stops, every delivered column is compared with the generated rows.
"""

import argparse
import os
import shutil
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from itertools import repeat
from pathlib import Path

from t3_wal_data import NativeReader, block_mismatches, emit, market_columns, quiet_logs

from hft_platform.recorder.loader import WALLoaderService
from hft_platform.recorder.wal import WALBatchWriter
from hft_platform.recorder.wal_segment import MAX_SEGMENT_ROWS


class StandInClient:
    def __init__(self) -> None:
        self.blocks: list[bytes] = []
        self.tokens: list[str] = []
        self.markers: list = []

    def command(self, _query, parameters):
        return sum(marker[1] == parameters["hash"] for marker in self.markers)

    def raw_insert(self, table, _names, payload, fmt, settings):
        if (table, fmt) != ("hft.market_data", "Native"):
            raise ValueError(table)
        self.blocks.append(payload)
        self.tokens.append(settings["insert_deduplication_token"])

    def insert(self, _table, data, column_names):
        self.markers.extend(data)


def warm_up(directory: str, columns) -> None:
    """Load every compiled kernel through the same writer and loader calls, untimed."""
    root = Path(tempfile.mkdtemp(dir=directory, prefix="t3-warm-"))
    try:
        writer = WALBatchWriter(str(root))
        writer._publish_segment(columns, {}, {})
        writer.stop()
        (root / "archive").mkdir()
        loader = WALLoaderService(str(root), str(root / "archive"))
        loader.ch_client = StandInClient()
        loader.process_files(force=True)
    finally:
        shutil.rmtree(root)


def drop_cached_pages(directory: Path) -> int:
    size = 0
    for path in directory.glob("batch_*"):
        fd = os.open(path, os.O_RDONLY)
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        os.close(fd)
        size += path.stat().st_size
    return size


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", required=True)
    parser.add_argument("--segments", type=int, default=16)
    parser.add_argument("--passes", type=int, default=5)
    parser.add_argument("--writers", type=int, default=4)
    parser.add_argument("--loaders", type=int, default=4)
    parser.add_argument("--shape", choices=("incremental", "redrawn"), default="incremental")
    args = parser.parse_args()
    quiet_logs()
    os.environ.update(HFT_WAL_BINARY_MARKET_DATA="1", HFT_WAL_LOADER_CONCURRENCY=str(args.loaders))
    with ThreadPoolExecutor(4) as pool:
        seeds = range(args.segments)
        sources = list(pool.map(lambda seed: market_columns(MAX_SEGMENT_ROWS, seed * 1_000_003, args.shape), seeds))
    by_first_sequence = {int(source.seq_no[0]): source for source in sources}
    rows = args.segments * MAX_SEGMENT_ROWS
    warm_up(args.directory, sources[0].slice(0, 1000))
    write_seconds = replay_seconds = 0.0
    size = mismatches = duplicates = missing = delivered = 0
    for _ in range(args.passes):
        root = Path(tempfile.mkdtemp(dir=args.directory, prefix="t3-wal-"))
        try:
            writer = WALBatchWriter(str(root))
            if not (writer._segment_enabled and writer._fsync_file_enabled) or writer._dir_fsync_min_ms:
                parser.error("needs the segment format with uncoalesced file and directory fsync")
            with ThreadPoolExecutor(args.writers) as pool:
                list(pool.map(lambda _: time.sleep(0.01), range(args.writers)))
                start = time.perf_counter()
                list(pool.map(writer._publish_segment, sources, repeat({}), repeat({})))
                write_seconds += time.perf_counter() - start
            writer.stop()
            size += drop_cached_pages(root)
            (root / "archive").mkdir()
            loader = WALLoaderService(str(root), str(root / "archive"))
            loader._strict_order = False
            client = loader.ch_client = StandInClient()
            start = time.perf_counter()
            loader.process_files(force=True)
            replay_seconds += time.perf_counter() - start
            seen = set()
            for payload in client.blocks:
                count, block = NativeReader(payload).block()
                first = int(block["seq_no"][0])
                duplicates += first in seen
                seen.add(first)
                delivered += count
                mismatches += block_mismatches(payload, by_first_sequence[first])
            missing += len(by_first_sequence.keys() - seen)
            missing += abs(len(list((root / "archive").iterdir())) - args.segments) + len(list(root.glob("batch_*")))
        finally:
            shutil.rmtree(root)
    total = rows * args.passes
    emit(
        shape=args.shape,
        rows=total,
        distinct_rows=rows,
        bytes_per_row=round(size / total, 2),
        file_megabytes=round(size / 1e6),
        writers=args.writers,
        write_seconds=round(write_seconds, 3),
        write_rows_s=round(total / write_seconds),
        loaders=args.loaders,
        replay_seconds=round(replay_seconds, 3),
        replay_rows_s=round(total / replay_seconds),
        delivered_rows=delivered,
        column_mismatches=mismatches,
        duplicate_segments=duplicates,
        missing_segments=missing,
        ratio_vs_busy_second_1812=round(total / replay_seconds / 1812),
        ratio_vs_design_11500=round(total / replay_seconds / 11_500),
        ratio_vs_measured_write=round(write_seconds / replay_seconds, 2),
    )
    if mismatches or duplicates or missing or delivered != total:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
