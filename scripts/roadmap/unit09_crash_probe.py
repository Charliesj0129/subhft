"""Kill a real WAL writer at three boundaries and inspect the resulting file.

This probes process crashes, not power loss, ClickHouse replay or disk failure.
"""

import argparse
import json
import os
import tempfile
import time
from pathlib import Path

from hft_platform.recorder.wal import WALWriter


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cases", type=int, default=1000)
    parser.add_argument("--directory", default="/tmp")
    args = parser.parse_args()
    if args.cases < 1:
        parser.error("--cases must be positive")
    failures = 0
    start = time.monotonic()
    with tempfile.TemporaryDirectory(dir=args.directory, prefix="unit09-crash-") as directory:
        writer = WALWriter(directory)
        writer._metrics = None
        path = Path(directory) / "orders_1.jsonl"
        for i in range(args.cases):
            stage = i % 3
            row = {"sequence": i, "price_scaled": 10000 + i}
            pid = os.fork()
            if pid == 0:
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
                        sync(*a, **k)
                        os._exit(21)

                    writer._maybe_fsync_dir = crash_after_dir_sync
                writer._write_sync_atomic(str(path), [row])
                os._exit(22)
            _, status = os.waitpid(pid, 0)
            if not os.WIFEXITED(status) or os.WEXITSTATUS(status) != 21:
                failures += 1
            if stage < 2:
                failures += path.exists()
            else:
                try:
                    failures += json.loads(path.read_text()) != row
                except (OSError, ValueError):
                    failures += 1
            path.unlink(missing_ok=True)
            for orphan in Path(directory).glob("*.tmp"):
                orphan.unlink()
    elapsed = time.monotonic() - start
    print(
        f"cases={args.cases} failures={failures} seconds={elapsed:.3f} projected_10M_hours={elapsed * 10_000_000 / args.cases / 3600:.2f}"
    )
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
