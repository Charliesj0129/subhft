#!/usr/bin/env python3
"""Inject synthetic callbacks through the actual ExecutionRouter in one process.

The duplicate workload replays one deal. The out-of-order workload sends unique
deals in reverse timestamp order within each batch; it is not a broker replay.
The optional time limit stops intake and drains the queue before reporting.
"""

import argparse
import asyncio
import logging
import os
import tempfile
import time
from pathlib import Path

import structlog

from hft_platform.execution.normalizer import RawExecEvent
from hft_platform.execution.positions import PositionStore
from hft_platform.execution.router import ExecutionRouter


class Sink:
    def publish_many_nowait(self, events: object) -> None:
        pass

    def publish_nowait(self, event: object) -> None:
        pass


async def run(mode: str, count: int, seconds: float, batch_size: int) -> None:
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.ERROR))
    with tempfile.TemporaryDirectory(prefix="unit04-") as tmp:
        os.environ["HFT_FILL_DEDUP_PERSIST_PATH"] = str(Path(tmp) / "dedup.jsonl")
        queue: asyncio.Queue = asyncio.Queue(maxsize=batch_size)
        store = PositionStore()
        router = ExecutionRouter(Sink(), queue, {}, store, lambda *_args: None)
        task = asyncio.create_task(router.run())
        base = {
            "ordno": "order",
            "code": "TEST",
            "action": "Buy",
            "price": 100,
            "quantity": 1,
            "account_id": "test-account",
            "custom_field": "test-strategy",
            "seqno": "0",
            "ts": 1_000_000_000,
        }
        duplicate = RawExecEvent("deal", base, 1_000_000_000)
        started = time.perf_counter()
        sent = 0
        while sent < count:
            if seconds and time.perf_counter() - started >= seconds:
                break
            size = min(batch_size, count - sent)
            for index in range(size):
                if mode == "duplicates":
                    raw = duplicate
                else:
                    identity = sent + size - index
                    raw = RawExecEvent(
                        "deal",
                        {**base, "seqno": str(identity), "ts": 1_000_000_000 + identity},
                        1_000_000_000,
                    )
                await queue.put(raw)
            sent += size
        await queue.join()
        elapsed = time.perf_counter() - started
        task.cancel()
        await task
        await router.flush_fill_dedup()
        net_qty = sum(position.net_qty for position in store.positions.values())
        expected = (1 if sent else 0) if mode == "duplicates" else sent
        errors = int(router.metrics.execution_router_errors_total._value.get())
        if net_qty != expected or errors:
            raise RuntimeError(f"unexpected net_qty={net_qty} expected={expected} router_errors={errors}")
        rate = sent / elapsed
        print(
            f"mode={mode} sent={sent} elapsed_s={elapsed:.3f} callbacks_per_s={rate:.1f} "
            f"net_qty={net_qty} router_errors={errors} target={count} "
            f"full_count_projected_s={count / rate:.1f} complete={sent == count}"
        )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("duplicates", "out-of-order"), required=True)
    parser.add_argument("--count", type=int, required=True)
    parser.add_argument("--seconds", type=float, default=0)
    parser.add_argument("--batch-size", type=int, default=128)
    args = parser.parse_args()
    if args.count < 1 or args.batch_size < 1 or args.seconds < 0:
        parser.error("count and batch size must be positive; seconds must be nonnegative")
    asyncio.run(run(args.mode, args.count, args.seconds, args.batch_size))


if __name__ == "__main__":
    main()
