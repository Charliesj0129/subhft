"""Measure what one durable WAL commit costs through the real segment writer.

One commit is one ``_publish_segment``: encode, write, file fsync, link, unlink,
directory fsync. Row counts follow a busy second (1,812), the design rate (11,500)
and the default batch (5,000). Compare with ``t3_wal_fsync_floor.py``, which measures
the device alone. Files are removed between commits, outside the timed region.
"""

import argparse
import shutil
import tempfile
import time
from pathlib import Path

import numpy as np
from t3_wal_data import emit, market_columns, quiet_logs
from t3_wal_fsync_floor import QUANTILES, filesystem_type

from hft_platform.recorder.wal import WALBatchWriter


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", required=True)
    parser.add_argument("--rows", type=int, default=5000)
    parser.add_argument("--seconds", type=float, default=120)
    args = parser.parse_args()
    if filesystem_type(args.directory) in {"tmpfs", "ramfs"}:
        parser.error("needs a durable filesystem")
    quiet_logs()
    root = Path(tempfile.mkdtemp(dir=args.directory, prefix="t3-commit-"))
    writer = WALBatchWriter(str(root))
    timings: dict[str, list[float]] = {"commit": [], "file": [], "dir": []}
    writer._record_fsync_latency = lambda target, elapsed_ms: timings[target].append(elapsed_ms * 1000)  # type: ignore[method-assign]
    try:
        batches = [market_columns(args.rows, seed) for seed in range(16)]
        writer._publish_segment(batches[0], {}, {})
        timings["file"].clear()
        timings["dir"].clear()
        deadline = time.monotonic() + args.seconds
        while time.monotonic() < deadline:
            batch = batches[len(timings["commit"]) % len(batches)]
            start = time.perf_counter_ns()
            writer._publish_segment(batch, {}, {})
            timings["commit"].append((time.perf_counter_ns() - start) / 1000)
            for path in root.glob("batch_*"):
                path.unlink()
        for name, values in timings.items():
            taken = np.array(values)
            quantiles = {f"p{q}_us": round(float(np.percentile(taken, q)), 1) for q in QUANTILES}
            emit(step=name, rows=args.rows, n=len(taken), **quantiles, share_within_500us=float((taken <= 500).mean()))
    finally:
        writer.stop()
        shutil.rmtree(root)


if __name__ == "__main__":
    main()
