"""Measure wall-clock budgets without coverage tracing overhead.

The no_cover marker leaves every timing and behavior assertion active. Existing
functional tests and the untimed checkpoint/replay cases still measure coverage.
"""

from __future__ import annotations

import asyncio
import gc
import json
import multiprocessing
import os
from collections import deque
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, fields
from hashlib import sha256
from typing import Any

import pytest
from coverage import Coverage

from hft_platform.core.timebase import now_ns
from hft_platform.risk import pending_exposure as pending

CAPACITY = 10_000
LIMIT = 50_000
BUDGET_NS = 1_000_000
BUY = ("a", "s", "X", "BUY")
SELL = ("a", "s", "X", "SELL")
DATE = "2026-12-04"


def untraced_latency[F: Callable[..., Any]](function: F) -> F:
    """Pause an active collector without invoking pytest-cov's empty --no-cov controller."""
    return pytest.mark.no_cover(function) if Coverage.current() is not None else function


def make_book(**capacities: int) -> tuple[pending.PendingExposureLedger, list[dict]]:
    book = pending.PendingExposureLedger(**capacities)
    records = [book.set_strategy_position("s", "X", 0), book.set_position("a", "s", "X", 0)]
    return book, records


def admit(book: pending.PendingExposureLedger, scope: tuple = BUY, qty: int = 1) -> tuple[tuple, dict]:
    record = book.admit(scope, qty, LIMIT, LIMIT)
    return (*scope, record["order_id"]), record


def measured(name: str, started: int) -> int:
    elapsed = now_ns() - started
    print(f"{name}: {elapsed} ns (budget {BUDGET_NS} ns)")
    return elapsed


def legacy_snapshot(book: pending.PendingExposureLedger) -> dict[str, Any]:
    state = {
        "capacities": [
            book.order_capacity,
            book.bucket_capacity,
            book.alias_capacity,
            book.deal_capacity,
            book.incident_capacity,
            book.reclaimed_alias_capacity,
        ],
        "seq": book.seq,
        "next_order_id": book.next_order_id,
        "orders": [[key, asdict(value)] for key, value in book.orders.items()],
        "deals": [[key, asdict(value)] for key, value in book.deals.items()],
        "aliases": list(book.aliases.items()),
        "alias_fifo": list(book._alias_fifo),
        "alias_orphans": list(book._alias_orphans.items()),
        "buckets": [[key, list(value)] for key, value in book._buckets.items()],
        "totals": [[key, list(value)] for key, value in book._totals.items()],
        "positions": list(book._positions.items()),
        "strategy_positions": list(book._strategy_positions.items()),
        "incidents": list(book._incidents.items()),
        "scope_counts": list(book._scope_counts.items()),
        "global_fault": book._global_fault,
        "pending_applies": list(book._pending_applies.items()),
        "orphans": list(book._orphans.items()),
        "deal_slots": book._deal_slots,
    }
    payload = json.dumps(state, sort_keys=True, separators=(",", ":"))
    return {"v": 2, "state": json.loads(payload), "sha256": sha256(payload.encode()).hexdigest()}


@pytest.mark.parametrize("pressure", ["bucket", "alias", "deal", "orphan"])
@untraced_latency
def test_capacity_refuses_with_bounded_cleanup_and_replays_10000_orders(pressure: str) -> None:
    capacities = {"order_capacity": CAPACITY, "bucket_capacity": 2, "alias_capacity": 1, "deal_capacity": 1}
    book, records = make_book(**capacities)
    records.append(book.set_position("b", "s", "X", 0))
    for _ in range(CAPACITY - 2):
        key, record = admit(book)
        records.extend((record, book.terminal(key, 0)))
    first, record = admit(book)
    records.append(record)
    second, record = admit(book, ("b", "s", "X", "BUY"))
    records.append(record)
    if pressure == "alias":
        records.append(book.ack(first, "occupied", trade_date=DATE))
    elif pressure in ("deal", "orphan"):
        records.append(book.observe_deal(first, "occupied", 1))
    checkpoint = book.snapshot()
    watermark = book.next_order_id
    started = now_ns()
    with pytest.raises(pending.ExposureLimitError) as failure:
        if pressure == "bucket":
            book.admit(SELL, 1, LIMIT, LIMIT)
        elif pressure == "alias":
            book.ack(second, "new", trade_date=DATE)
        elif pressure == "deal":
            book.observe_deal(second, "new", 1)
        else:
            book.orphan("a", "X", "new", 1)
    elapsed = measured(f"{pressure} pressure", started)
    assert elapsed < BUDGET_NS
    fault = failure.value.record
    assert fault is not None
    assert fault["args"][-1] == tuple(range(1, pending.RECLAIM_BUDGET + 1))
    assert len(book.orders) == CAPACITY - pending.RECLAIM_BUDGET
    assert first in book.orders and second in book.orders
    assert book.next_order_id == watermark
    assert book.frozen("a", "X")
    records.append(fault)
    started = now_ns()
    cancel = book.terminal(second, 0)
    assert measured(f"{pressure} frozen cancel", started) < BUDGET_NS
    records.append(cancel)
    assert book.orders[second].state == "terminal"
    full = pending.PendingExposureLedger.replay(records, **capacities)
    tail = pending.PendingExposureLedger.replay([fault, cancel], snapshot=checkpoint)
    assert full.snapshot() == tail.snapshot() == book.snapshot() == legacy_snapshot(book)


@pytest.mark.parametrize("metadata", ["aliases", "deals"])
@untraced_latency
def test_admission_refuses_large_terminal_metadata_without_unbounded_cleanup(metadata: str) -> None:
    book, records = make_book()
    heavy, record = admit(book, qty=CAPACITY if metadata == "deals" else 1)
    records.append(record)
    for index in range(CAPACITY):
        identity = str(index)
        if metadata == "aliases":
            records.append(book.ack(heavy, identity, trade_date=DATE))
        else:
            records.append(book.observe_deal(heavy, identity, 1))
            begin = book.begin_apply(heavy, identity)
            assert begin is not None
            records.extend((begin, book.finish_apply(heavy, identity, begin["seq"])))
    started = now_ns()
    records.append(book.terminal(heavy, CAPACITY if metadata == "deals" else 0))
    assert measured(f"terminal with 10000 {metadata}", started) < BUDGET_NS
    for _ in range(CAPACITY - 1):
        _, record = admit(book)
        records.append(record)
    checkpoint = book.snapshot()
    started = now_ns()
    with pytest.raises(pending.ExposureLimitError) as failure:
        book.admit(BUY, 1, LIMIT, LIMIT)
    assert measured(f"admission with 10000 {metadata}", started) < BUDGET_NS
    fault = failure.value.record
    assert fault is not None and fault["args"][-1] == ()
    assert len(book.orders) == CAPACITY
    assert book.next_order_id == CAPACITY + 1
    assert len(getattr(book.orders[heavy], metadata)) == CAPACITY
    records.append(fault)
    tail = pending.PendingExposureLedger.replay([fault], snapshot=checkpoint)
    assert tail.snapshot() == book.snapshot() == legacy_snapshot(book)
    assert pending.PendingExposureLedger.replay(records).snapshot() == book.snapshot()


@pytest.fixture
def populated_book() -> tuple[pending.PendingExposureLedger, dict, list[tuple]]:
    book = pending.PendingExposureLedger()
    keys = []
    for index in range(CAPACITY):
        symbol = f"X{index}"
        book.set_strategy_position("s", symbol, 0)
        book.set_position("a", "s", symbol, 0)
        key, _ = admit(book, ("a", "s", symbol, "BUY"))
        book.ack(key, str(index), trade_date=DATE)
        book.observe_deal(key, str(index), 1)
        keys.append(key)
    return book, legacy_snapshot(book), keys


def immutable(value: Any) -> bool:
    if isinstance(value, tuple):
        return all(immutable(child) for child in value)
    return value is None or type(value) in (str, int, bool)


@pytest.fixture
def process_worker() -> Any:
    with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn")) as executor:
        assert executor.submit(os.getpid).result(timeout=10) != os.getpid()
        yield executor


_received_packets: list[tuple] = []


def receive_packet(packet: tuple) -> None:
    _received_packets.append(packet)


def persist_received(path: str) -> tuple[int, int, str, int]:
    capture = pending.LedgerCapture.from_packets(_received_packets)
    gc.collect()
    result = capture.serialize()
    with open(path, "w") as output:
        json.dump(result, output)
    gc.collect()
    return os.getpid(), result["state"]["seq"], result["sha256"], len(result["state"]["orders"])


@pytest.fixture
def checkpoint_artifact(populated_book: tuple, tmp_path: Any) -> Any:
    path = tmp_path / "checkpoint.json"
    yield path
    assert json.loads(path.read_text()) == populated_book[1]


async def handoff(capture: pending.LedgerCapture, worker: ProcessPoolExecutor) -> list[int]:
    iterator = capture.packets()
    timings = []
    while True:
        started = now_ns()
        packet = next(iterator, None)
        elapsed = now_ns() - started
        timings.append(elapsed)
        if packet is None:
            break
        assert immutable(packet)
        assert len(packet) <= pending.HANDOFF_CHUNK
        await asyncio.wrap_future(worker.submit(receive_packet, packet))
    return timings


@pytest.mark.parametrize("finish", ["exhaust", "cancel", "cancel_unstarted"])
@untraced_latency
def test_snapshot_releases_replaced_capture_with_bounded_owner_calls(
    populated_book: tuple, monkeypatch: pytest.MonkeyPatch, finish: str
) -> None:
    class OwnerLoop:
        def __init__(self) -> None:
            self.ready: deque[tuple] = deque()

        def call_soon(self, callback: Callable, *args: Any) -> None:
            self.ready.append((callback, args))

    loop = OwnerLoop()
    monkeypatch.setattr(pending.asyncio, "get_running_loop", lambda: loop)
    book, _, keys = populated_book
    iterator = book.capture().packets()
    timings = []
    if finish != "cancel_unstarted":
        started = now_ns()
        assert next(iterator) is not None
        timings.append(now_ns() - started)
    for index, key in enumerate(keys):
        begin = book.begin_apply(key, str(index))
        assert begin is not None
        book.finish_apply(key, str(index), begin["seq"])
        book.terminal(key, 1)
        replacement, _ = admit(book, key[:4])
        book.ack(replacement, f"new-{index}", trade_date=DATE)
        book.observe_deal(replacement, f"new-{index}", 1)
    if finish == "exhaust":
        while True:
            started = now_ns()
            packet = next(iterator, None)
            timings.append(now_ns() - started)
            if packet is None:
                break
            assert len(packet) <= pending.HANDOFF_CHUNK
    else:
        started = now_ns()
        iterator.close()
        timings.append(now_ns() - started)
    print(f"snapshot {finish}: max {max(timings)} ns; final {timings[-1]} ns")
    assert max(timings) < BUDGET_NS
    assert loop.ready
    release_timings = []
    while loop.ready:
        callback, args = loop.ready.popleft()
        started = now_ns()
        callback(*args)
        release_timings.append(now_ns() - started)
    print(f"snapshot {finish} release: max {max(release_timings)} ns; {len(release_timings)} calls")
    assert max(release_timings) < BUDGET_NS
    assert len(release_timings) > 1
    assert len(book.orders) == len(book.aliases) == len(book.deals) == CAPACITY
    assert book.next_order_id == CAPACITY * 2 + 1


@pytest.mark.asyncio
@untraced_latency
async def test_snapshot_hands_off_immutable_rows_and_serializes_only_on_worker(
    populated_book: tuple,
    process_worker: ProcessPoolExecutor,
    checkpoint_artifact: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    book, expected, keys = populated_book

    def reject_owner_json(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("owner process must not serialize loop captures")

    monkeypatch.setattr(pending, "json", SimpleNamespace(dumps=reject_owner_json, loads=reject_owner_json))
    captures = []
    timings = []
    for _ in range(8):
        started = now_ns()
        captured = book.snapshot()
        timings.append(now_ns() - started)
        captures.append(captured)
    print(f"snapshot 10000 orders/all maps: max {max(timings)} ns; samples {timings}")
    assert max(timings) < BUDGET_NS
    assert all(isinstance(capture, pending.LedgerCapture) for capture in captures)
    captured = captures[-1]
    assert all(immutable(getattr(captured, field.name)) for field in fields(captured))
    with pytest.raises(pending.ExposureError, match="worker process"):
        captured.serialize()
    with pytest.raises(pending.ExposureError, match="worker process"):
        await asyncio.to_thread(captured.serialize)
    packet_times = await handoff(captured, process_worker)
    print(f"incremental checkpoint handoff: max {max(packet_times)} ns; {len(packet_times)} packets")
    assert max(packet_times) < BUDGET_NS
    serialization = process_worker.submit(persist_received, str(checkpoint_artifact))
    for key in keys:
        book.terminal(key, 1)
    worker_pid, sequence, checksum, count = await asyncio.wrap_future(serialization)
    assert worker_pid != os.getpid()
    assert checksum == expected["sha256"]
    assert sequence == captured.seq < book.seq
    assert count == CAPACITY
    assert book.orders[keys[0]].deals == ["0"]


@pytest.mark.asyncio
@untraced_latency
async def test_snapshot_stays_bounded_after_10000_readonly_revalidations() -> None:
    book, _ = make_book()
    keys = [admit(book)[0] for _ in range(CAPACITY)]
    for key in keys:
        book.revalidate(key, LIMIT, LIMIT)
    started = now_ns()
    captured = book.snapshot()
    assert measured("snapshot after 10000 revalidations", started) < BUDGET_NS
    assert isinstance(captured, pending.LedgerCapture)
    assert not book._dirty_orders
    for key in keys:
        book.mark_sent(key)
    for key in keys:
        assert book.mark_sent(key) is None
    started = now_ns()
    after_duplicates = book.snapshot()
    assert measured("snapshot after 10000 duplicates", started) < BUDGET_NS
    assert not book._dirty_orders
    assert isinstance(after_duplicates, pending.LedgerCapture)
    assert after_duplicates.seq == captured.seq + CAPACITY


def test_checkpoint_chunks_preserve_insertion_order_after_churn_and_replay() -> None:
    book, records = make_book(order_capacity=65, alias_capacity=65, deal_capacity=65, reclaimed_alias_capacity=1030)
    saved = []
    for index in range(1200):
        key, record = admit(book)
        records.append(record)
        records.append(book.ack(key, str(index), trade_date=DATE))
        records.append(book.terminal(key, 0))
        if index % 127 == 0:
            saved.append((len(records), book.capture(), legacy_snapshot(book)))
    expected = legacy_snapshot(book)
    for offset, capture, checkpoint in saved:
        assert capture.serialize() == checkpoint
        restored = pending.PendingExposureLedger.replay(records[offset:], snapshot=checkpoint)
        assert restored.snapshot() == expected
    assert book.snapshot() == expected
    assert book.next_order_id == 1201
    assert len(book._alias_fifo) == 1030
    assert len(book._frozen_orders._frozen) <= len(book.orders)


@untraced_latency
def test_admission_success_within_cleanup_budget_keeps_ids_increasing() -> None:
    book, records = make_book(bucket_capacity=2)
    records.append(book.set_position("b", "s", "X", 0))
    for _ in range(pending.RECLAIM_BUDGET):
        key, record = admit(book)
        records.extend((record, book.terminal(key, 0)))
    live, record = admit(book, ("b", "s", "X", "BUY"))
    records.append(record)
    before = book.capture().serialize()
    started = now_ns()
    newest, record = admit(book, SELL)
    assert measured("successful budget-limited admission", started) < BUDGET_NS
    records.append(record)
    assert newest[4] == pending.RECLAIM_BUDGET + 2
    assert list(book.orders) == [live, newest]
    full = pending.PendingExposureLedger.replay(records, bucket_capacity=2)
    tail = pending.PendingExposureLedger.replay([record], snapshot=before)
    assert full.snapshot() == tail.snapshot() == book.snapshot()


def test_checkpoint_refreshes_resolved_orphan_without_order_key_in_record() -> None:
    book, records = make_book()
    key, record = admit(book)
    records.append(record)
    orphan = book.orphan("a", "X", "d", 1)
    assert orphan is not None
    records.extend((orphan, book.observe_deal(key, "d", 1)))
    before = book.snapshot()
    resolution = book.resolve_orphan(orphan["seq"], "d")
    records.append(resolution)
    checkpoint = book.snapshot()
    assert checkpoint["state"]["orders"][0][1]["unresolved_orphans"] == 0
    assert checkpoint == legacy_snapshot(book)
    assert pending.PendingExposureLedger.replay([resolution], snapshot=before).snapshot() == checkpoint
    assert pending.PendingExposureLedger.replay(records).snapshot() == checkpoint


@pytest.fixture
def nested_alias_book() -> tuple:
    book, _ = make_book()
    heavy, _ = admit(book)
    for index in range(CAPACITY):
        book.ack(heavy, str(index), trade_date=DATE)
    keys = [admit(book)[0] for _ in range(CAPACITY - 1)]
    return book, keys, legacy_snapshot(book)


@pytest.fixture
def nested_artifact(nested_alias_book: tuple, tmp_path: Any) -> Any:
    path = tmp_path / "nested.json"
    yield path
    assert json.loads(path.read_text()) == nested_alias_book[2]


@pytest.mark.asyncio
@untraced_latency
async def test_serialization_isolates_10000_aliases_and_gc_from_owner(
    process_worker: ProcessPoolExecutor,
    nested_alias_book: tuple,
    nested_artifact: Any,
) -> None:
    book, keys, expected = nested_alias_book
    started = now_ns()
    captured = book.snapshot()
    assert measured("snapshot with 10000 nested aliases", started) < BUDGET_NS
    assert isinstance(captured, pending.LedgerCapture)
    packet_times = await handoff(captured, process_worker)
    print(f"nested checkpoint handoff: max {max(packet_times)} ns; {len(packet_times)} packets")
    assert max(packet_times) < BUDGET_NS
    serialization = process_worker.submit(persist_received, str(nested_artifact))
    timings = []
    for key in keys:
        started = now_ns()
        book.revalidate(key, LIMIT, LIMIT)
        timings.append(now_ns() - started)
    worker_pid, sequence, checksum, count = await asyncio.wrap_future(serialization)
    print(f"owner revalidation during process serialization/GC: max {max(timings)} ns")
    assert max(timings) < BUDGET_NS
    assert worker_pid != os.getpid()
    assert sequence == captured.seq
    assert count == CAPACITY
    assert checksum == expected["sha256"]


@pytest.mark.parametrize("damage", ["truncated", "trailing", "bad_marker"])
def test_checkpoint_handoff_rejects_incomplete_or_extra_packets(damage: str) -> None:
    book, _ = make_book()
    admit(book)
    capture = book.capture()
    packets = list(capture.packets())
    restored = pending.LedgerCapture.from_packets(packets)
    assert restored == capture
    assert restored.serialize() == legacy_snapshot(book)
    if damage == "truncated":
        packets[-1] = packets[-1][:-1]
    elif damage == "trailing":
        packets.append(((),))
    else:
        packets[0] = ((-1,), *packets[0][1:])
    with pytest.raises(pending.ExposureError, match="handoff"):
        pending.LedgerCapture.from_packets(packets)


def test_replay_preserves_successful_journal_from_larger_cleanup_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    book, records = make_book(bucket_capacity=2)
    records.append(book.set_position("b", "s", "X", 0))
    count = pending.RECLAIM_BUDGET + 1
    for _ in range(count):
        key, record = admit(book)
        records.extend((record, book.terminal(key, 0)))
    _, record = admit(book, ("b", "s", "X", "BUY"))
    records.append(record)
    before = book.snapshot()
    with monkeypatch.context() as older:
        older.setattr(pending, "RECLAIM_BUDGET", count)
        newest, record = admit(book, SELL)
    records.append(record)
    assert newest[4] == count + 2
    assert len(book.orders) == 2
    full = pending.PendingExposureLedger.replay(records, bucket_capacity=2)
    tail = pending.PendingExposureLedger.replay([record], snapshot=before)
    assert full.snapshot() == tail.snapshot() == book.snapshot() == legacy_snapshot(book)


def test_checkpoint_serialization_requires_process_after_owner_loop_stops() -> None:
    from concurrent.futures import ThreadPoolExecutor

    book, _ = make_book()
    admit(book)

    async def owner_capture() -> pending.LedgerCapture:
        captured = book.snapshot()
        assert isinstance(captured, pending.LedgerCapture)
        with pytest.raises(pending.ExposureError, match="worker process"):
            captured.serialize()
        with pytest.raises(pending.ExposureError, match="worker process"):
            pending.LedgerCapture.from_packets(captured.packets())
        return captured

    captured = asyncio.run(owner_capture())
    with pytest.raises(pending.ExposureError, match="worker process"):
        captured.serialize()
    offline = book.capture()
    with ThreadPoolExecutor(max_workers=1) as executor:
        with pytest.raises(pending.ExposureError, match="worker process"):
            executor.submit(offline.serialize).result(timeout=5)
        with pytest.raises(pending.ExposureError, match="worker process"):
            executor.submit(pending.LedgerCapture.from_packets, tuple(captured.packets())).result(timeout=5)
    assert offline.serialize() == legacy_snapshot(book)
