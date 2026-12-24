"""Measure the unwired ledger in memory, excluding durable IO and broker RTT.

Run with .venv/bin/python tests/benchmark/micro_bench_pending_exposure.py.
All identifiers and positions are synthetic. Each sample first fills the order
capacity, then measures steady-state reclamation with normal GC enabled.

The throughput section reports orders per second. The latency section times every
owner-loop call that the 1 ms owner-call budget covers (capacity refusals, frozen
cancels, terminals owning 10,000 aliases or deals, snapshots, packet extraction,
capture release callbacks and revalidation while a worker process serializes) and
reports the slowest and median call per scenario against BUDGET_NS. The unit suite
asserts only structure; this harness owns the wall-clock budget. Pass
--enforce-budget to exit non-zero when any scenario exceeds it.
"""

import argparse
import asyncio
import gc
import json
import multiprocessing
import os
import platform
import sys
from collections import deque
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from statistics import median
from typing import Any

from hft_platform.core.timebase import now_ns
from hft_platform.risk import pending_exposure as pending
from hft_platform.risk.pending_exposure import RECLAIM_BUDGET, ExposureLimitError, PendingExposureLedger

BUDGET_NS = 1_000_000
CAPACITY = 10_000
LIMIT = 50_000
BUY = ("a", "s", "X", "BUY")
SELL = ("a", "s", "X", "SELL")
DATE = "2026-12-04"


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


class Probe:
    """Collect elapsed nanoseconds per named owner call."""

    def __init__(self) -> None:
        self.samples: dict[str, list[int]] = {}

    def add(self, name: str, elapsed: int) -> None:
        self.samples.setdefault(name, []).append(elapsed)

    def report(self) -> list[dict[str, Any]]:
        return [
            {
                "scenario": name,
                "calls": len(values),
                "max_ns": max(values),
                "median_ns": int(median(values)),
                "budget_ns": BUDGET_NS,
                "within_budget": max(values) < BUDGET_NS,
            }
            for name, values in self.samples.items()
        ]


def timed(probe: Probe, name: str, function: Callable[..., Any], *args: Any) -> Any:
    start = now_ns()
    result = function(*args)
    probe.add(name, now_ns() - start)
    return result


def refused(probe: Probe, name: str, attempt: Callable[[], Any]) -> dict[str, Any]:
    start = now_ns()
    try:
        attempt()
    except ExposureLimitError as failure:
        probe.add(name, now_ns() - start)
        if failure.record is None:
            raise AssertionError(f"{name} refused without a journal record") from failure
        return failure.record
    raise AssertionError(f"{name} was admitted")


def prepared(**capacities: int) -> PendingExposureLedger:
    book = PendingExposureLedger(**capacities)
    book.set_strategy_position("s", "X", 0)
    book.set_position("a", "s", "X", 0)
    return book


def admit(book: PendingExposureLedger, scope: tuple = BUY, qty: int = 1) -> tuple:
    return (*scope, book.admit(scope, qty, LIMIT, LIMIT)["order_id"])


def populated() -> tuple[PendingExposureLedger, list[tuple]]:
    book = PendingExposureLedger()
    keys = []
    for index in range(CAPACITY):
        symbol = f"X{index}"
        book.set_strategy_position("s", symbol, 0)
        book.set_position("a", "s", symbol, 0)
        key = admit(book, ("a", "s", symbol, "BUY"))
        book.ack(key, str(index), trade_date=DATE)
        book.observe_deal(key, str(index), 1)
        keys.append(key)
    return book, keys


class OwnerLoop:
    def __init__(self) -> None:
        self.ready: deque[tuple[Callable[..., Any], tuple]] = deque()

    def call_soon(self, callback: Callable[..., Any], *args: Any) -> None:
        self.ready.append((callback, args))


_received_packets: list[tuple] = []


def receive_packet(packet: tuple) -> None:
    _received_packets.append(packet)


def persist_received() -> tuple[int, int, int]:
    capture = pending.LedgerCapture.from_packets(_received_packets)
    gc.collect()
    result = capture.serialize()
    gc.collect()
    return os.getpid(), result["state"]["seq"], len(result["state"]["orders"])


def worker_process() -> ProcessPoolExecutor:
    executor = ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"))
    if executor.submit(os.getpid).result(timeout=60) == os.getpid():
        raise AssertionError("worker shares the owner process")
    return executor


async def handoff(probe: Probe, name: str, capture: pending.LedgerCapture, worker: ProcessPoolExecutor) -> None:
    iterator = capture.packets()
    while True:
        start = now_ns()
        packet = next(iterator, None)
        probe.add(name, now_ns() - start)
        if packet is None:
            return
        if len(packet) > pending.HANDOFF_CHUNK:
            raise AssertionError("packet exceeds HANDOFF_CHUNK")
        await asyncio.wrap_future(worker.submit(receive_packet, packet))


def capacity_pressure(probe: Probe, pressure: str) -> None:
    book = prepared(order_capacity=CAPACITY, bucket_capacity=2, alias_capacity=1, deal_capacity=1)
    book.set_position("b", "s", "X", 0)
    for _ in range(CAPACITY - 2):
        book.terminal(admit(book), 0)
    first = admit(book)
    second = admit(book, ("b", "s", "X", "BUY"))
    if pressure == "alias":
        book.ack(first, "occupied", trade_date=DATE)
    elif pressure in ("deal", "orphan"):
        book.observe_deal(first, "occupied", 1)
    attempts = {
        "bucket": partial(book.admit, SELL, 1, LIMIT, LIMIT),
        "alias": partial(book.ack, second, "new", trade_date=DATE),
        "deal": partial(book.observe_deal, second, "new", 1),
        "orphan": partial(book.orphan, "a", "X", "new", 1),
    }
    fault = refused(probe, f"{pressure}_pressure_refusal", attempts[pressure])
    if len(fault["args"][-1]) != RECLAIM_BUDGET:
        raise AssertionError("pressure did not bound its cleanup")
    timed(probe, f"{pressure}_pressure_frozen_cancel", book.terminal, second, 0)


def metadata_pressure(probe: Probe, metadata: str) -> None:
    book = prepared()
    deals = metadata == "deals"
    heavy = admit(book, qty=CAPACITY if deals else 1)
    for index in range(CAPACITY):
        identity = str(index)
        if deals:
            book.observe_deal(heavy, identity, 1)
            begin = book.begin_apply(heavy, identity)
            if begin is None:
                raise AssertionError("fresh deal was not begun")
            book.finish_apply(heavy, identity, begin["seq"])
        else:
            book.ack(heavy, identity, trade_date=DATE)
    timed(probe, f"terminal_with_10000_{metadata}", book.terminal, heavy, CAPACITY if deals else 0)
    for _ in range(CAPACITY - 1):
        admit(book)
    refused(probe, f"admission_with_10000_{metadata}", partial(book.admit, BUY, 1, LIMIT, LIMIT))


def budget_limited_admission(probe: Probe) -> None:
    book = prepared(bucket_capacity=2)
    book.set_position("b", "s", "X", 0)
    for _ in range(RECLAIM_BUDGET):
        book.terminal(admit(book), 0)
    admit(book, ("b", "s", "X", "BUY"))
    timed(probe, "successful_budget_limited_admission", book.admit, SELL, 1, LIMIT, LIMIT)


def snapshot_release(probe: Probe, finish: str) -> None:
    loop = OwnerLoop()
    original = pending.asyncio.get_running_loop
    pending.asyncio.get_running_loop = lambda: loop
    try:
        book, keys = populated()
        iterator = book.capture().packets()
        if finish != "cancel_unstarted":
            timed(probe, f"snapshot_{finish}_packet", next, iterator)
        for index, key in enumerate(keys):
            begin = book.begin_apply(key, str(index))
            if begin is None:
                raise AssertionError("fresh deal was not begun")
            book.finish_apply(key, str(index), begin["seq"])
            book.terminal(key, 1)
            replacement = admit(book, key[:4])
            book.ack(replacement, f"new-{index}", trade_date=DATE)
            book.observe_deal(replacement, f"new-{index}", 1)
        if finish == "exhaust":
            while True:
                start = now_ns()
                packet = next(iterator, None)
                probe.add(f"snapshot_{finish}_packet", now_ns() - start)
                if packet is None:
                    break
        else:
            timed(probe, f"snapshot_{finish}_close", iterator.close)
        if not loop.ready:
            raise AssertionError("replaced capture was not handed to the owner loop")
        while loop.ready:
            callback, args = loop.ready.popleft()
            timed(probe, f"snapshot_{finish}_release_callback", callback, *args)
    finally:
        pending.asyncio.get_running_loop = original


async def snapshot_handoff(probe: Probe) -> None:
    book, keys = populated()
    captures = [timed(probe, "snapshot_10000_orders_all_maps", book.snapshot) for _ in range(8)]
    with worker_process() as worker:
        await handoff(probe, "snapshot_handoff_packet", captures[-1], worker)
        serialization = worker.submit(persist_received)
        for key in keys:
            book.terminal(key, 1)
        worker_pid, sequence, count = await asyncio.wrap_future(serialization)
    if worker_pid == os.getpid() or count != CAPACITY or sequence != captures[-1].seq:
        raise AssertionError("worker receipt does not match the handed-off capture")


async def readonly_snapshots(probe: Probe) -> None:
    book = prepared()
    keys = [admit(book) for _ in range(CAPACITY)]
    for key in keys:
        book.revalidate(key, LIMIT, LIMIT)
    timed(probe, "snapshot_after_10000_revalidations", book.snapshot)
    for key in keys:
        book.mark_sent(key)
    for key in keys:
        book.mark_sent(key)
    timed(probe, "snapshot_after_10000_duplicates", book.snapshot)


async def nested_aliases(probe: Probe) -> None:
    book = prepared()
    heavy = admit(book)
    for index in range(CAPACITY):
        book.ack(heavy, str(index), trade_date=DATE)
    keys = [admit(book) for _ in range(CAPACITY - 1)]
    captured = timed(probe, "snapshot_with_10000_nested_aliases", book.snapshot)
    with worker_process() as worker:
        await handoff(probe, "nested_handoff_packet", captured, worker)
        serialization = worker.submit(persist_received)
        for key in keys:
            timed(probe, "revalidate_during_worker_serialization_and_gc", book.revalidate, key, LIMIT, LIMIT)
        worker_pid, sequence, count = await asyncio.wrap_future(serialization)
    if worker_pid == os.getpid() or count != CAPACITY or sequence != captured.seq:
        raise AssertionError("worker receipt does not match the nested capture")


async def loop_scenarios(probe: Probe) -> None:
    await snapshot_handoff(probe)
    await readonly_snapshots(probe)
    await nested_aliases(probe)


def owner_call_latency(repeats: int) -> dict[str, Any]:
    probe = Probe()
    for _ in range(repeats):
        for pressure in ("bucket", "alias", "deal", "orphan"):
            capacity_pressure(probe, pressure)
        for metadata in ("aliases", "deals"):
            metadata_pressure(probe, metadata)
        budget_limited_admission(probe)
        for finish in ("exhaust", "cancel", "cancel_unstarted"):
            snapshot_release(probe, finish)
        asyncio.run(loop_scenarios(probe))
    scenarios = probe.report()
    for row in scenarios:
        status = "ok" if row["within_budget"] else "OVER BUDGET"
        print(
            f"{row['scenario']}: max {row['max_ns']} ns median {row['median_ns']} ns "
            f"over {row['calls']} calls (budget {BUDGET_NS} ns) {status}",
            file=sys.stderr,
        )
    return {
        "budget_ns": BUDGET_NS,
        "all_within_budget": all(row["within_budget"] for row in scenarios),
        "scenarios": scenarios,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--orders", type=int, default=50000)
    parser.add_argument("--capacity", type=int, default=10000)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--section", choices=("all", "throughput", "latency"), default="all")
    parser.add_argument("--enforce-budget", action="store_true", help="exit 1 when any owner call exceeds BUDGET_NS")
    args = parser.parse_args()
    if min(args.orders, args.capacity, args.repeats) < 1:
        parser.error("orders, capacity and repeats must be positive")
    result: dict[str, Any] = {
        "python": platform.python_version(),
        "orders_per_sample": args.orders,
        "capacity": args.capacity,
        "repeats": args.repeats,
        "durable_io": False,
    }
    if args.section != "latency":
        result["results"] = [
            measure(mode, args.orders, args.capacity, args.repeats) for mode in ("reserve", "cancel", "fill")
        ]
        result["pressure"] = bucket_pressure(args.capacity)
    within = True
    if args.section != "throughput":
        result["owner_call_latency"] = owner_call_latency(args.repeats)
        within = result["owner_call_latency"]["all_within_budget"]
    print(json.dumps(result, indent=2))
    return 0 if within or not args.enforce_budget else 1


if __name__ == "__main__":
    sys.exit(main())
