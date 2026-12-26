"""Measure durable segment writes and their replay through the real loader.

Write: generated columns in memory -> encode -> checksum -> file fsync -> link ->
directory fsync, using the writer method the recorder service calls. It excludes
turning Python events into columns; ``t3_wal_recorder_path.py`` measures that.
The service holds one lock around this call, so it writes with one thread.

Replay: one ``WALLoaderService.process_files`` call over all written files, whose pages
are dropped from the cache first: claim, read, verify, decode, build the ClickHouse
block, deduplication lookup, insert, marker, archive with fsync. Both start after an
untimed warm-up that loads the compiled kernels.

The client is a stand-in, so ClickHouse's own insert time is excluded. Inside the timed
region it compares every byte of each block with the block expected for those rows; the
expected blocks are first checked column by column against the generated rows by a
reader that shares no code with the encoder.
"""

import argparse
import os
import shutil
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from itertools import repeat
from pathlib import Path

import numpy as np
from numba import njit
from t3_wal_data import NativeReader, block_mismatches, emit, market_columns, quiet_logs

from hft_platform.recorder.loader import WALLoaderService
from hft_platform.recorder.wal import WALBatchWriter
from hft_platform.recorder.wal_native import market_data_block
from hft_platform.recorder.wal_segment import MAX_SEGMENT_ROWS, encode_segment, verify_segment


@njit(cache=True, nogil=True)
def differing_bytes(left, right) -> int:
    count = 0
    for index in range(len(left)):
        count += left[index] != right[index]
    return count


class StandInClient:
    def __init__(self, expected: dict[int, np.ndarray]) -> None:
        self.expected = expected
        self.stored: Counter = Counter()
        self.markers: set[str] = set()
        self.tokens: set[str] = set()
        self.rows = self.wrong_bytes = 0

    def command(self, _query, parameters):
        return int(parameters["hash"] in self.markers)

    def raw_insert(self, table, _names, payload, fmt, settings):
        if (table, fmt) != ("hft.market_data", "Native"):
            raise ValueError(table)
        rows, block = NativeReader(payload).block()
        first = int(block["seq_no"][0])
        expected = self.expected[first]
        delivered = np.frombuffer(payload, dtype=np.uint8)
        same_size = len(expected) == len(delivered)
        self.wrong_bytes += differing_bytes(delivered, expected) if same_size else len(expected)
        self.rows += rows
        self.stored[first] += 1
        self.tokens.add(settings["insert_deduplication_token"])

    def insert(self, _table, data, column_names):
        self.markers.add(data[0][1])


def expected_blocks(sources: list) -> dict[int, np.ndarray]:
    blocks = {}
    for source in sources:
        _names, block = market_data_block(verify_segment(b"".join(encode_segment(source, "expected"))))
        if block_mismatches(block.payload, source):
            raise SystemExit("the expected block differs from the generated rows")
        blocks[int(source.seq_no[0])] = np.array(block.payload, dtype=np.uint8)
    return blocks


def warm_up(directory: str, columns) -> None:
    """Load every compiled kernel through the same writer and loader calls, untimed."""
    root = Path(tempfile.mkdtemp(dir=directory, prefix="t3-warm-"))
    try:
        writer = WALBatchWriter(str(root))
        writer._publish_segment(columns, {}, {})
        writer.stop()
        (root / "archive").mkdir()
        loader = WALLoaderService(str(root), str(root / "archive"))
        loader.ch_client = StandInClient(expected_blocks([columns]))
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
    parser.add_argument("--segments", type=int, default=8)
    parser.add_argument("--passes", type=int, default=12)
    parser.add_argument("--writers", type=int, default=4)
    parser.add_argument("--loaders", type=int, default=4)
    parser.add_argument("--shape", choices=("incremental", "redrawn"), default="incremental")
    args = parser.parse_args()
    quiet_logs()
    os.environ.update(HFT_WAL_BINARY_MARKET_DATA="1", HFT_WAL_LOADER_CONCURRENCY=str(args.loaders))
    with ThreadPoolExecutor(4) as pool:
        seeds = range(args.segments)
        sources = list(pool.map(lambda seed: market_columns(MAX_SEGMENT_ROWS, seed * 1_000_003, args.shape), seeds))
    expected = expected_blocks(sources)
    warm_up(args.directory, sources[0].slice(0, 1000))
    root = Path(tempfile.mkdtemp(dir=args.directory, prefix="t3-wal-"))
    batches = sources * args.passes
    total = len(batches) * MAX_SEGMENT_ROWS
    try:
        writer = WALBatchWriter(str(root))
        if not (writer._segment_enabled and writer._fsync_file_enabled) or writer._dir_fsync_min_ms:
            parser.error("needs the segment format with uncoalesced file and directory fsync")
        waits: list[float] = []
        writer._record_fsync_latency = lambda _target, elapsed_ms: waits.append(elapsed_ms)  # type: ignore[method-assign]
        with ThreadPoolExecutor(args.writers) as pool:
            list(pool.map(lambda _: time.sleep(0.01), range(args.writers)))
            start = time.perf_counter()
            list(pool.map(writer._publish_segment, batches, repeat({}), repeat({})))
            write_seconds = time.perf_counter() - start
        writer.stop()
        size = drop_cached_pages(root)
        (root / "archive").mkdir()
        loader = WALLoaderService(str(root), str(root / "archive"))
        loader._strict_order = False
        client = loader.ch_client = StandInClient(expected)
        start = time.perf_counter()
        loader.process_files(force=True)
        replay_seconds = time.perf_counter() - start
        archived = len(list((root / "archive").iterdir()))
        left = len(list(root.glob("batch_*")))
    finally:
        shutil.rmtree(root)
    wrong_segments = sum(abs(client.stored[first] - args.passes) for first in expected)
    wrong_files = abs(archived - len(batches)) + left + abs(len(client.tokens) - len(batches))
    emit(
        shape=args.shape,
        rows=total,
        distinct_rows=args.segments * MAX_SEGMENT_ROWS,
        bytes_per_row=round(size / total, 2),
        file_megabytes=round(size / 1e6),
        writers=args.writers,
        write_seconds=round(write_seconds, 3),
        write_rows_s=round(total / write_seconds),
        fsync_share_of_writer_time=round(sum(waits) / 1000 / (write_seconds * args.writers), 2),
        loaders=args.loaders,
        replay_seconds=round(replay_seconds, 3),
        replay_rows_s=round(total / replay_seconds),
        delivered_rows=client.rows,
        wrong_bytes=client.wrong_bytes,
        lost_or_repeated_segments=wrong_segments,
        wrong_files_or_tokens=wrong_files,
        ratio_vs_busy_second_1812=round(total / replay_seconds / 1812),
        ratio_vs_design_11500=round(total / replay_seconds / 11_500),
        ratio_vs_measured_write=round(write_seconds / replay_seconds, 2),
    )
    if client.wrong_bytes or wrong_segments or wrong_files or client.rows != total:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
