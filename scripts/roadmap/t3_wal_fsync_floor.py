"""Establish the durable-write floor of the filesystem before blaming the WAL code.

Every sample is one write followed by one device flush on a file whose blocks are
already allocated and written, so no extent or size metadata has to be committed.
That is the least work any durable log can ask of this device: a WAL that also
creates, links and unlinks files can only be slower. The timed region holds the
write and the flush; ``timer_ns`` is the cost of the clock calls themselves.

The script refuses filesystems that keep data in memory. A durable-write figure
from tmpfs would measure a function call.
"""

import argparse
import json
import mmap
import os
import subprocess
import sys
import tempfile
import time

import numpy as np

FILE_BYTES = 64 * 1024 * 1024
QUANTILES = (50, 99, 99.9, 99.99)


def emit(record: dict) -> None:
    sys.stdout.write(json.dumps(record) + "\n")
    sys.stdout.flush()


def filesystem_type(directory: str) -> str:
    result = subprocess.run(["stat", "-f", "-c", "%T", directory], capture_output=True, text=True, check=True)
    return result.stdout.strip()


def timer_overhead_ns(samples: int = 1_000_000) -> float:
    values = np.empty(samples, dtype=np.int64)
    for i in range(samples):
        start = time.perf_counter_ns()
        values[i] = time.perf_counter_ns() - start
    return float(np.percentile(values, 50))


def open_preallocated(path: str, direct: bool) -> int:
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    os.posix_fallocate(fd, 0, FILE_BYTES)
    zeros = bytes(1024 * 1024)
    for offset in range(0, FILE_BYTES, len(zeros)):
        os.pwrite(fd, zeros, offset)
    os.fsync(fd)
    if not direct:
        return fd
    os.close(fd)
    return os.open(path, os.O_RDWR | os.O_DIRECT)


def measure(directory: str, size: int, seconds: float, samples: int, direct: bool) -> dict:
    values = np.empty(samples, dtype=np.int64)
    buffer = mmap.mmap(-1, max(size, mmap.PAGESIZE))
    holder, path = tempfile.mkstemp(dir=directory, prefix="t3-fsync-")
    os.close(holder)
    fd = open_preallocated(path, direct)
    try:
        view = memoryview(buffer)[:size]
        slots = FILE_BYTES // size
        for warm in range(200):
            os.pwrite(fd, view, (warm % slots) * size)
            os.fdatasync(fd)
        count = 0
        deadline = time.monotonic() + seconds
        started = time.monotonic()
        while count < samples and time.monotonic() < deadline:
            view[0:8] = count.to_bytes(8, "little")
            offset = (count % slots) * size
            start = time.perf_counter_ns()
            os.pwrite(fd, view, offset)
            os.fdatasync(fd)
            values[count] = time.perf_counter_ns() - start
            count += 1
        elapsed = time.monotonic() - started
        view.release()
    finally:
        os.close(fd)
        os.unlink(path)
    taken = values[:count]
    result = {"bytes": size, "io": "direct" if direct else "buffered", "n": count, "seconds": round(elapsed, 1)}
    for quantile in QUANTILES:
        result[f"p{quantile}_us"] = round(float(np.percentile(taken, quantile)) / 1000, 1)
    result["min_us"] = round(float(taken.min()) / 1000, 1)
    result["max_us"] = round(float(taken.max()) / 1000, 1)
    result["share_within_500us"] = round(float((taken <= 500_000).mean()), 6)
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", required=True)
    parser.add_argument("--sizes", default="512,4096,16384,65536,262144,1048576")
    parser.add_argument("--seconds", type=float, default=20.0)
    parser.add_argument("--samples", type=int, default=1_000_000)
    parser.add_argument("--io", choices=("buffered", "direct", "both"), default="both")
    args = parser.parse_args()
    kind = filesystem_type(args.directory)
    if kind in {"tmpfs", "ramfs"}:
        parser.error(f"{args.directory} is {kind}: a flush there is not durable")
    emit({"filesystem": kind, "timer_ns": timer_overhead_ns(), "cpus": os.cpu_count(), "load": os.getloadavg()})
    for size in (int(value) for value in args.sizes.split(",")):
        for direct in {"buffered": (False,), "direct": (True,), "both": (False, True)}[args.io]:
            emit(measure(args.directory, size, args.seconds, args.samples, direct))


if __name__ == "__main__":
    main()
