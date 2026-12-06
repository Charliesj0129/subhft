"""Measure local checkpoint parse plus checkpoint-only position restoration.

This excludes broker reconciliation, process startup and durable event replay.
The one-position checkpoint is read repeatedly from the local filesystem cache.
"""

from __future__ import annotations

import argparse
import tempfile
import time
from pathlib import Path

import numpy as np

import hft_platform.execution.positions as positions_module
from hft_platform.contracts.execution import FillEvent, Side
from hft_platform.execution.checkpoint import PositionCheckpointWriter
from hft_platform.execution.positions import PositionStore
from hft_platform.execution.startup_recon import StartupPositionVerifier


class _QuietLog:
    def info(self, *args, **kwargs):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=1_000_000)
    args = parser.parse_args()
    if args.count <= 0:
        parser.error("count must be positive")
    store = PositionStore()
    store.metrics = None
    store.on_fill(FillEvent("f", "account", "o", "strategy", "SYM", Side.BUY, 1, 1_000_000, 0, 0, 1, 1))
    samples = np.empty(args.count, dtype=np.int64)
    with tempfile.TemporaryDirectory(prefix="roadmap05-recovery-") as directory:
        path = str(Path(directory) / "checkpoint.json")
        PositionCheckpointWriter(store, path=path).write_checkpoint()
        recovered = PositionStore()
        verifier = StartupPositionVerifier(client=None, position_store=recovered, checkpoint_path=path)
        positions_module.logger = _QuietLog()
        for i in range(args.count):
            start = time.perf_counter_ns()
            data = PositionCheckpointWriter.load_checkpoint(path)
            if data is None:
                raise RuntimeError("checkpoint could not be loaded")
            result = verifier._recover_checkpoint_only(data["positions"], "account")
            samples[i] = time.perf_counter_ns() - start
            if result.positions_loaded != 1 or recovered._recovery_positions["account:strategy:SYM"]["net_qty"] != 1:
                raise AssertionError("restored position differs from checkpoint")
            recovered._recovery_positions.clear()
    samples.sort()
    print(
        f"mode=local_checkpoint_restore samples={args.count} timer=perf_counter_ns "
        f"p50_ns={samples[args.count // 2]} p99_ns={samples[args.count * 99 // 100]} "
        f"p99_99_ns={samples[args.count * 9999 // 10000]}"
    )


if __name__ == "__main__":
    main()
