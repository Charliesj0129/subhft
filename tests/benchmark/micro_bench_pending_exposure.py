"""Measure the unwired ledger in memory, excluding durable IO and broker RTT.

Run with .venv/bin/python tests/benchmark/micro_bench_pending_exposure.py.
All identifiers and positions are synthetic. Each sample first fills the order
capacity, then measures steady-state reclamation with normal GC enabled.
"""

import argparse
import json
import platform
from statistics import median

from hft_platform.core.timebase import now_ns
from hft_platform.risk.pending_exposure import RECLAIM_BUDGET, ExposureLimitError, PendingExposureLedger


def cycle(book: PendingExposureLedger, mode: str) -> int:
    number = book.next_order_id
    scope = ("a", "s", "X", "BUY" if mode != "fill" or number % 2 else "SELL")
    record = book.admit(scope, 1, 10, 10)
    key = (*scope, record["order_id"])
    if mode == "reserve":
        book.terminal(key, 0)
        return 2
    book.mark_sent(key)
    book.ack(key, str(number), trade_date="2026-12-04")
    if mode == "cancel":
        book.terminal(key, 0)
        return 4
    deal_id = str(number)
    book.observe_deal(key, deal_id, 1)
    begin = book.begin_apply(key, deal_id)
    if begin is None:
        raise AssertionError("fresh deal was not begun")
    book.finish_apply(key, deal_id, begin["seq"])
    book.terminal(key, 1)
    return 7


def measure(mode: str, orders: int, capacity: int, repeats: int) -> dict:
    samples = []
    for _ in range(repeats):
        book = PendingExposureLedger(order_capacity=capacity, alias_capacity=capacity, deal_capacity=capacity)
        book.set_strategy_position("s", "X", 0)
        book.set_position("a", "s", "X", 0)
        for _ in range(capacity):
            cycle(book, mode)
        start = now_ns()
        operations = 0
        for _ in range(orders):
            operations += cycle(book, mode)
        elapsed = now_ns() - start
        if len(book.orders) != capacity or book.sums("a", "s", "X", "BUY") != (0, 0):
            raise AssertionError("steady-state exposure or capacity mismatch")
        samples.append(
            {
                "elapsed_ns": elapsed,
                "orders_per_second": orders * 1_000_000_000 // elapsed,
                "operations_per_second": operations * 1_000_000_000 // elapsed,
                "ns_per_order": elapsed // orders,
            }
        )
    return {
        "mode": mode,
        "median_orders_per_second": median(s["orders_per_second"] for s in samples),
        "samples": samples,
    }


def bucket_pressure(capacity: int) -> dict:
    book = PendingExposureLedger(order_capacity=capacity + 2, bucket_capacity=2)
    book.set_strategy_position("s", "X", 0)
    book.set_position("a", "s", "X", 0)
    book.set_position("b", "s", "X", 0)
    for _ in range(capacity):
        admission = book.admit(("a", "s", "X", "BUY"), 1, 10, 10)
        book.terminal(("a", "s", "X", "BUY", admission["order_id"]), 0)
    book.admit(("a", "s", "X", "BUY"), 1, 10, 10)
    book.admit(("b", "s", "X", "BUY"), 1, 10, 10)
    start = now_ns()
    try:
        book.admit(("a", "s", "X", "SELL"), 1, 10, 10)
    except ExposureLimitError as failure:
        elapsed = now_ns() - start
        if failure.record is None:
            raise AssertionError("pressure did not journal cleanup") from failure
        evicted = len(failure.record["args"][-1])
        if evicted != min(capacity, RECLAIM_BUDGET) or len(book.orders) != capacity + 2 - evicted:
            raise AssertionError("pressure did not bound cleanup and preserve live orders") from failure
        return {"mode": "bucket_pressure", "evicted_orders": evicted, "elapsed_ns": elapsed}
    raise AssertionError("full live buckets admitted a new bucket")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--orders", type=int, default=50000)
    parser.add_argument("--capacity", type=int, default=10000)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if min(args.orders, args.capacity, args.repeats) < 1:
        parser.error("orders, capacity and repeats must be positive")
    result = {
        "python": platform.python_version(),
        "orders_per_sample": args.orders,
        "capacity": args.capacity,
        "repeats": args.repeats,
        "durable_io": False,
        "results": [measure(mode, args.orders, args.capacity, args.repeats) for mode in ("reserve", "cancel", "fill")],
        "pressure": bucket_pressure(args.capacity),
    }
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
