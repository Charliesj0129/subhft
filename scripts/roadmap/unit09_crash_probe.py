"""Kill a real WAL writer at three boundaries and inspect the resulting file.

This probes process crashes, not power loss, ClickHouse replay or disk failure.
"""

import argparse
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from hft_platform.recorder._loader_wal import process_single_file
from hft_platform.recorder.wal import WALWriter


def _crash_writer(writer, path, row, stage):
    """The child must reach the intended boundary. Any other exit fails the case."""
    if stage == 0:
        writer._maybe_fsync_file = lambda *a, **k: os._exit(21)
    elif stage == 1:
        original_file_sync = writer._maybe_fsync_file

        def crash_after_file_sync(*a, sync=original_file_sync, **k):
            sync(*a, **k)
            os._exit(21)

        writer._maybe_fsync_file = crash_after_file_sync
    else:
        original_dir_sync = writer._maybe_fsync_dir

        def crash_after_dir_sync(*a, sync=original_dir_sync, **k):
            synced = sync(*a, **k)
            os._exit(21 if synced else 23)

        writer._maybe_fsync_dir = crash_after_dir_sync
    writer._write_sync_atomic(str(path), [row])
    os._exit(22)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cases", type=int, default=1000)
    parser.add_argument("--directory", default=tempfile.gettempdir())
    args = parser.parse_args()
    if args.cases < 1:
        parser.error("--cases must be positive")
    failures = 0
    start = time.monotonic()
    with tempfile.TemporaryDirectory(dir=args.directory, prefix="unit09-crash-") as directory:
        writer = WALWriter(directory)
        writer._metrics = None
        if not writer._fsync_file_enabled:
            parser.error("crash boundaries require file fsync")
        archive = Path(directory) / "archive"
        archive.mkdir()
        seen = []

        def insert(table, batch, name):
            if table != "orders":
                return False
            seen.extend(batch)
            return True

        loader = SimpleNamespace(
            _claim_registry=SimpleNamespace(try_claim=lambda name: True, release_claim=lambda name: None),
            _strict_order=False,
            _insert_with_dedup=insert,
            _manifest_enabled=False,
            _loader_stats_lock=threading.Lock(),
            _last_processed_ts=0,
            _processed_files_total=0,
            archive_dir=str(archive),
        )
        for i in range(args.cases):
            path = Path(directory) / f"orders_{i}.jsonl"
            stage = i % 3
            row = {"sequence": i, "price_scaled": 10000 + i}
            pid = os.fork()
            if pid == 0:
                _crash_writer(writer, path, row, stage)
            _, status = os.waitpid(pid, 0)
            if not os.WIFEXITED(status) or os.WEXITSTATUS(status) != 21:
                failures += 1
            if stage < 2:
                failures += path.exists()
            else:
                try:
                    failures += json.loads(path.read_text()) != row
                    seen.clear()
                    failures += not process_single_file(loader, str(path), force=True)
                    failures += seen != [row] or path.exists() or not (archive / path.name).is_file()
                    (archive / path.name).unlink(missing_ok=True)
                except (OSError, ValueError):
                    failures += 1
            path.unlink(missing_ok=True)
            for orphan in Path(directory).glob("*.tmp"):
                orphan.unlink()
    elapsed = time.monotonic() - start
    sys.stdout.write(
        f"cases={args.cases} replayed={loader._processed_files_total} failures={failures} seconds={elapsed:.3f} projected_10M_hours={elapsed * 10_000_000 / args.cases / 3600:.2f}\n"
    )
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
