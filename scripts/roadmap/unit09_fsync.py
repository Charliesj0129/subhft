"""Measure file fsync latency with a dirty byte on every sample.

The temporary file is created on the filesystem selected by --directory.
Results do not represent production disks, directory fsync, or end-to-end WAL.
"""

import argparse
import os
import tempfile
import time

import numpy as np


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", default="/tmp")
    parser.add_argument("--samples", type=int, default=1_000_000)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples must be positive")
    samples = np.empty(args.samples, dtype=np.int64)
    with tempfile.TemporaryFile(dir=args.directory) as file:
        fd = file.fileno()
        for i in range(args.samples):
            os.pwrite(fd, bytes((i & 255,)), 0)
            start = time.perf_counter_ns()
            os.fsync(fd)
            samples[i] = time.perf_counter_ns() - start
            if (i + 1) % 100_000 == 0:
                print(f"completed={i + 1}", flush=True)
    p50, p99, p9999 = np.percentile(samples, [50, 99, 99.99]) / 1000
    print(f"samples={args.samples} fsync_us p50={p50:.3f} p99={p99:.3f} p99.99={p9999:.3f}")


if __name__ == "__main__":
    main()
