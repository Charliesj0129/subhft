"""Local unit-05 measurements; never contacts a broker or production.

Latencies include Python call and timer overhead. Checkpoint timing covers only
the loader, not broker reconciliation or a complete service restart.
"""

from __future__ import annotations

import argparse
import random
import tempfile
import time
from pathlib import Path

import numpy as np

from hft_platform.contracts.execution import FillEvent, Side
from hft_platform.contracts.strategy import IntentType
from hft_platform.execution.checkpoint import PositionCheckpointWriter
from hft_platform.execution.mtm import MarkToMarketCalculator
from hft_platform.execution.positions import Position, PositionStore
from hft_platform.gateway.exposure import ExposureKey, ExposureStore


def fill(side: Side, qty: int = 1, price: int = 1_000_000, fee: int = 3) -> FillEvent:
    return FillEvent("fill", "account", "order", "strategy", "SYM", side, qty, price, fee, 1, 1, 1)


def stress(count: int) -> None:
    rng = random.Random(5)
    pos = Position("account", "strategy", "SYM")
    qty = avg = pnl = fees = 0
    started = time.perf_counter()
    for i in range(count):
        side = Side.BUY if rng.getrandbits(1) else Side.SELL
        amount = rng.randrange(1, 6)
        price = rng.randrange(900_000, 1_100_001)
        charge = rng.randrange(0, 10)
        signed = amount if side == Side.BUY else -amount
        if qty and (qty > 0) != (signed > 0):
            closing = min(abs(qty), amount)
            pnl += (price - avg) * closing * (1 if qty > 0 else -1)
            old_qty = qty
            qty += signed
            if qty == 0:
                avg = 0
            elif (qty > 0) != (old_qty > 0):
                avg = price
        else:
            total = abs(qty) * avg + amount * price
            qty += signed
            avg = (total * 2 + abs(qty)) // (2 * abs(qty))
        fees += charge
        pos.update(fill(side, amount, price, charge))
        if (pos.net_qty, pos.avg_price_scaled, pos.realized_pnl_scaled, pos.fees_scaled) != (qty, avg, pnl, fees):
            raise AssertionError(f"accounting mismatch at event {i + 1}")
    elapsed = time.perf_counter() - started
    print(f"events={count} mismatches=0 seconds={elapsed:.3f} events_per_second={count / elapsed:.0f}")
    print(f"projected_1e9_seconds={1_000_000_000 * elapsed / count:.1f} seed=5")


def latency(mode: str, count: int) -> None:
    store = PositionStore()
    store.metrics = None
    buy, sell = fill(Side.BUY), fill(Side.SELL)
    store.on_fill(buy)
    exposure = ExposureStore()
    key = ExposureKey("account", "strategy", "SYM")
    mtm = MarkToMarketCalculator(store, lambda _: 1_010_000)
    samples = np.empty(count, dtype=np.int64)
    with tempfile.TemporaryDirectory(prefix="roadmap05-") as directory:
        path = str(Path(directory) / "checkpoint.json")
        PositionCheckpointWriter(store, path=path).write_checkpoint()
        for i in range(count):
            if mode == "position":
                event = sell if i % 2 == 0 else buy
                start = time.perf_counter_ns()
                result = store.on_fill(event)
                samples[i] = time.perf_counter_ns() - start
                assert result.net_qty == (0 if i % 2 == 0 else 1)
            elif mode == "exposure":
                start = time.perf_counter_ns()
                result = exposure.check_and_update_typed(
                    key, intent_type=IntentType.NEW, price=10_000, qty=1, order_key="order"
                )
                samples[i] = time.perf_counter_ns() - start
                assert result == (True, "OK")
                assert exposure.release_by_order("order") == 10_000
            elif mode == "mtm":
                start = time.perf_counter_ns()
                result = mtm.snapshot()
                samples[i] = time.perf_counter_ns() - start
                assert result.complete and result.total_scaled == 10_000
            else:
                start = time.perf_counter_ns()
                result = PositionCheckpointWriter.load_checkpoint(path)
                samples[i] = time.perf_counter_ns() - start
                assert result is not None and len(result["positions"]) == 1
    samples.sort()
    print(
        f"mode={mode} samples={count} timer=time.perf_counter_ns "
        f"p50_ns={samples[count // 2]} p99_ns={samples[(count * 99) // 100]} "
        f"p99_99_ns={samples[(count * 9999) // 10000]}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("stress", "position", "exposure", "mtm", "checkpoint"))
    parser.add_argument("--count", type=int, default=1_000_000)
    args = parser.parse_args()
    if args.count <= 0:
        parser.error("--count must be positive")
    if args.mode == "stress":
        stress(args.count)
    else:
        latency(args.mode, args.count)


if __name__ == "__main__":
    main()
