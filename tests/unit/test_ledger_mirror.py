"""Tests for the ledger mirror (risk/ledger_mirror.py) driven by a synthetic journal writer."""

from __future__ import annotations

import mmap
import struct
from collections.abc import Callable
from typing import Any

import pytest

from hft_platform.risk import ledger_mirror
from hft_platform.risk.ledger_checksum import state_checksum
from hft_platform.risk.ledger_mirror import (
    COMMIT_XOR,
    RECORD_BYTES,
    HaltRequest,
    LedgerMirror,
    MirrorConfig,
    Op,
    RingJournalSource,
    encode_record,
    pack_scope,
)

BUY = 0
SELL = 1
CONFIG = MirrorConfig(
    account="A",
    strategies=("s0", "s1"),
    symbols=("X", "Y"),
    account_limit=10,
    strategy_limit=10,
)


class Clock:
    def __init__(self, now: int = 10**9) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now


class _Child:
    def __init__(self, store: dict[tuple[Any, ...], float], key: tuple[Any, ...]) -> None:
        self._store = store
        self._key = key

    def set(self, value: float) -> None:
        self._store[self._key] = value


class _Gauge:
    def __init__(self) -> None:
        self.values: dict[tuple[Any, ...], float] = {}

    def labels(self, **labels: str) -> _Child:
        return _Child(self.values, tuple(sorted(labels.items())))


class FakeMetrics:
    def __init__(self) -> None:
        self.bus_consumer_lag = _Gauge()
        self.circuit_breaker_state = _Gauge()


class KernelWriter:
    """Independent integer model of a kernel ledger that journals into a ring."""

    def __init__(self, buffer: Any = None, capacity: int = 64, step: int = 1000) -> None:
        self.capacity = capacity
        self.buffer = bytearray(capacity * RECORD_BYTES) if buffer is None else buffer
        self.seq = 0
        self.ts = step
        self.step = step
        self.state_seq = 0
        self.next_order = 0
        self.next_deal = 0
        self.positions: dict[tuple[int, int], int] = {}
        self.working: dict[tuple[int, int, int], int] = {}
        self.unapplied: dict[tuple[int, int, int], int] = {}
        self.orders: dict[int, dict[str, int]] = {}

    def put(
        self,
        seq: int,
        op: int,
        order_id: int = 0,
        packed: int = 0,
        qty: int = 0,
        price: int = 0,
        slot: int | None = None,
    ) -> None:
        position = (seq - 1) % self.capacity if slot is None else slot
        offset = position * RECORD_BYTES
        self.buffer[offset : offset + RECORD_BYTES] = encode_record(seq, op, order_id, packed, qty, price, self.ts)
        self.ts += self.step

    def emit(
        self, op: int, order_id: int = 0, packed: int = 0, qty: int = 0, price: int = 0, state: bool = True
    ) -> int:
        self.seq += 1
        self.put(self.seq, op, order_id, packed, qty, price)
        if state:
            self.state_seq += 1
        return self.seq

    def corrupt_commit(self, seq: int) -> None:
        offset = ((seq - 1) % self.capacity) * RECORD_BYTES + RECORD_BYTES - 8
        self.buffer[offset : offset + 8] = struct.pack("<q", 0x1234)

    def checksum(self) -> int:
        keys = set(self.working) | set(self.unapplied)
        buckets = {key: (self.working.get(key, 0), self.unapplied.get(key, 0)) for key in keys}
        return state_checksum(self.positions, buckets)

    def start(self) -> None:
        self.emit(Op.EPOCH_START, state=False)

    def seed(self, strategy: int, symbol: int, qty: int) -> None:
        self.positions[(strategy, symbol)] = qty
        self.emit(Op.SEED_POSITION, packed=pack_scope(strategy, symbol, BUY), qty=qty)

    def admit(self, strategy: int, symbol: int, side: int, qty: int) -> int:
        self.next_order += 1
        order_id = self.next_order
        self.orders[order_id] = {"s": strategy, "y": symbol, "side": side, "w": qty, "u": 0, "c": 0, "d": 0}
        key = (strategy, symbol, side)
        self.working[key] = self.working.get(key, 0) + qty
        self.emit(Op.ADMIT, order_id, pack_scope(strategy, symbol, side), qty, 5_000_000)
        return order_id

    def _scope(self, order_id: int) -> int:
        order = self.orders[order_id]
        return pack_scope(order["s"], order["y"], order["side"])

    def _fill_to(self, order_id: int, cumulative: int) -> None:
        order = self.orders[order_id]
        delta = cumulative - order["c"]
        key = (order["s"], order["y"], order["side"])
        self.working[key] -= delta
        self.unapplied[key] = self.unapplied.get(key, 0) + delta
        order["c"] = cumulative
        order["w"] -= delta
        order["u"] += delta

    def mark_sent(self, order_id: int) -> None:
        self.emit(Op.MARK_SENT, order_id, self._scope(order_id))

    def ack(self, order_id: int, cumulative: int = -1) -> None:
        if cumulative >= 0:
            self._fill_to(order_id, cumulative)
        self.emit(Op.ACK, order_id, self._scope(order_id), cumulative)

    def observe(self, order_id: int, qty: int) -> int:
        order = self.orders[order_id]
        self.next_deal += 1
        order["d"] += qty
        self._fill_to(order_id, max(order["c"], order["d"]))
        self.emit(Op.OBSERVE_DEAL, order_id, self._scope(order_id), qty, self.next_deal)
        return self.next_deal

    def begin(self, order_id: int, deal: int) -> None:
        self.emit(Op.BEGIN_APPLY, order_id, self._scope(order_id), 0, deal)

    def finish(self, order_id: int, deal: int, qty: int) -> None:
        order = self.orders[order_id]
        key = (order["s"], order["y"], order["side"])
        self.unapplied[key] -= qty
        order["u"] -= qty
        sign = 1 if order["side"] == BUY else -1
        self.positions[(order["s"], order["y"])] += sign * qty
        self.emit(Op.FINISH_APPLY, order_id, self._scope(order_id), 0, deal)

    def terminal(self, order_id: int, cumulative: int) -> None:
        order = self.orders[order_id]
        self._fill_to(order_id, cumulative)
        self.working[(order["s"], order["y"], order["side"])] -= order["w"]
        order["w"] = 0
        self.emit(Op.TERMINAL, order_id, self._scope(order_id), cumulative)

    def abort(self, order_id: int) -> None:
        order = self.orders[order_id]
        self.working[(order["s"], order["y"], order["side"])] -= order["w"]
        order["w"] = 0
        self.emit(Op.ABORT_UNCALLED, order_id, self._scope(order_id))

    def checkpoint(self, checksum: int | None = None, state_seq: int | None = None) -> int:
        self.emit(
            Op.CHECKPOINT,
            packed=self.checksum() if checksum is None else checksum,
            qty=self.state_seq if state_seq is None else state_seq,
            state=False,
        )
        return self.seq


def make_mirror(
    writer: KernelWriter,
    clock: Callable[[], int] | None = None,
    metrics: FakeMetrics | None = None,
    **kwargs: Any,
) -> tuple[LedgerMirror, list[HaltRequest]]:
    halts: list[HaltRequest] = []
    mirror = LedgerMirror(
        RingJournalSource(writer.buffer),
        CONFIG,
        halts.append,
        clock=clock or Clock(),
        metrics=(lambda: metrics) if metrics is not None else (lambda: None),
        **kwargs,
    )
    return mirror, halts


def clean_lifecycle(writer: KernelWriter) -> None:
    writer.start()
    writer.seed(0, 0, 0)
    writer.seed(1, 1, 3)
    first = writer.admit(0, 0, BUY, 5)
    writer.mark_sent(first)
    writer.ack(first)
    deal = writer.observe(first, 2)
    writer.begin(first, deal)
    writer.finish(first, deal, 2)
    writer.checkpoint()
    second = writer.admit(0, 0, SELL, 2)
    writer.mark_sent(second)
    writer.terminal(second, 0)
    writer.checkpoint()
    third = writer.admit(1, 1, BUY, 1)
    writer.abort(third)
    fourth = writer.admit(1, 1, BUY, 1)
    writer.mark_sent(fourth)
    writer.abort(fourth)
    writer.checkpoint()
    writer.terminal(first, 2)
    writer.checkpoint()


def test_record_layout_matches_the_shared_spec() -> None:
    raw = struct.pack("<8q", 7, 1, 3, (1 << 32) | (2 << 16) | 1, 5, 12345, 99, 7 ^ 0x5A5A5A5A5A5A5A5A)
    assert len(raw) == 64
    assert encode_record(7, Op.ADMIT, 3, pack_scope(1, 2, 1), 5, 12345, 99) == raw
    assert COMMIT_XOR == 0x5A5A5A5A5A5A5A5A


def test_clean_stream_applies_every_record_without_halt() -> None:
    writer = KernelWriter()
    clean_lifecycle(writer)
    mirror, halts = make_mirror(writer)
    applied = mirror.drain(max_records=1000)
    assert applied == writer.seq
    assert halts == []
    assert not mirror.halted
    assert mirror.applied_seq == writer.seq
    assert mirror.state_seq == writer.state_seq
    assert mirror.checkpoints_verified == 4


def test_clean_stream_through_wrapped_ring_has_no_halt() -> None:
    writer = KernelWriter(capacity=8)
    mirror, halts = make_mirror(writer)
    writer.start()
    writer.seed(0, 0, 0)
    for _ in range(30):
        order = writer.admit(0, 0, BUY, 1)
        writer.mark_sent(order)
        writer.terminal(order, 0)
        writer.checkpoint()
        mirror.drain(max_records=100)
    assert halts == []
    assert mirror.applied_seq == writer.seq
    assert mirror.checkpoints_verified == 30


def test_clean_stream_over_mmap_source_has_no_halt() -> None:
    region = mmap.mmap(-1, 64 * RECORD_BYTES)
    writer = KernelWriter(buffer=region, capacity=64)
    clean_lifecycle(writer)
    mirror, halts = make_mirror(writer)
    assert mirror.drain(max_records=1000) == writer.seq
    assert halts == []
    mirror._source.close()
    region.close()


def test_read_only_source_is_consumed_without_writes() -> None:
    writer = KernelWriter()
    clean_lifecycle(writer)
    frozen = bytes(writer.buffer)
    halts: list[HaltRequest] = []
    mirror = LedgerMirror(RingJournalSource(frozen), CONFIG, halts.append, clock=Clock(), metrics=lambda: None)
    assert mirror.drain(max_records=1000) == writer.seq
    assert halts == []
    assert frozen == bytes(writer.buffer)


def test_injected_divergence_halts_exactly_once_with_reason() -> None:
    writer = KernelWriter()
    writer.start()
    writer.seed(0, 0, 0)
    order = writer.admit(0, 0, BUY, 4)
    writer.mark_sent(order)
    writer.positions[(0, 0)] += 1
    writer.checkpoint()
    mirror, halts = make_mirror(writer)
    for _ in range(3):
        mirror.drain(max_records=100)
    writer.admit(0, 0, BUY, 1)
    mirror.drain(max_records=100)
    assert len(halts) == 1
    assert halts[0].reason == "divergence"
    assert "checksum" in halts[0].detail
    assert halts[0].seq == writer.seq - 1
    assert mirror.halted
    assert mirror.checkpoints_verified == 0


def test_checkpoint_state_sequence_mismatch_halts_as_divergence() -> None:
    writer = KernelWriter()
    writer.start()
    writer.seed(0, 0, 0)
    writer.checkpoint(state_seq=writer.state_seq + 1)
    mirror, halts = make_mirror(writer)
    mirror.drain(max_records=100)
    assert [halt.reason for halt in halts] == ["divergence"]
    assert "state seq" in halts[0].detail


def test_gap_in_sequence_halts_exactly_once() -> None:
    writer = KernelWriter()
    writer.start()
    writer.seed(0, 0, 0)
    writer.seq += 1
    writer.seed(1, 1, 0)
    mirror, halts = make_mirror(writer)
    mirror.drain(max_records=100)
    mirror.drain(max_records=100)
    assert [halt.reason for halt in halts] == ["gap"]
    assert mirror.applied_seq == 2


def test_empty_slot_before_committed_record_halts_as_gap() -> None:
    writer = KernelWriter()
    writer.start()
    writer.seed(0, 0, 0)
    writer.put(4, Op.SEED_POSITION, packed=pack_scope(1, 1, BUY))
    mirror, halts = make_mirror(writer)
    mirror.drain(max_records=100)
    assert [halt.reason for halt in halts] == ["gap"]
    assert "empty" in halts[0].detail


def test_writer_lapping_the_reader_halts_as_gap() -> None:
    writer = KernelWriter(capacity=8)
    writer.start()
    writer.seed(0, 0, 0)
    for _ in range(18):
        writer.admit(0, 0, BUY, 1)
    mirror, halts = make_mirror(writer)
    mirror.drain(max_records=100)
    assert [halt.reason for halt in halts] == ["gap"]
    assert mirror.applied_seq == 0


def test_reordered_records_halt_with_reorder_reason() -> None:
    writer = KernelWriter()
    writer.start()
    writer.seed(0, 0, 0)
    writer.put(4, Op.SEED_POSITION, packed=pack_scope(1, 1, BUY), slot=2)
    writer.put(3, Op.SEED_POSITION, packed=pack_scope(1, 0, BUY), slot=3)
    mirror, halts = make_mirror(writer)
    mirror.drain(max_records=100)
    mirror.drain(max_records=100)
    assert [halt.reason for halt in halts] == ["reorder"]
    assert mirror.applied_seq == 2


def test_duplicate_sequence_halts_with_reorder_reason() -> None:
    writer = KernelWriter()
    writer.start()
    writer.seed(0, 0, 0)
    writer.put(2, Op.SEED_POSITION, packed=pack_scope(0, 0, BUY), slot=2)
    mirror, halts = make_mirror(writer)
    mirror.drain(max_records=100)
    assert [halt.reason for halt in halts] == ["reorder"]


def test_torn_middle_record_halts_immediately() -> None:
    writer = KernelWriter()
    writer.start()
    writer.seed(0, 0, 0)
    writer.seed(1, 1, 0)
    writer.corrupt_commit(3)
    writer.seed(0, 1, 0)
    writer.seed(1, 0, 0)
    mirror, halts = make_mirror(writer)
    mirror.drain(max_records=100)
    mirror.drain(max_records=100)
    assert [halt.reason for halt in halts] == ["torn_middle"]
    assert mirror.applied_seq == 2


def test_torn_tail_waits_for_grace_then_halts() -> None:
    clock = Clock(1_000)
    writer = KernelWriter()
    writer.start()
    writer.seed(0, 0, 0)
    writer.seed(1, 1, 0)
    writer.corrupt_commit(3)
    mirror, halts = make_mirror(writer, clock=clock, torn_tail_grace_ns=500)
    mirror.drain(max_records=100)
    assert halts == []
    assert mirror.applied_seq == 2
    clock.now += 499
    mirror.drain(max_records=100)
    assert halts == []
    clock.now += 1
    mirror.drain(max_records=100)
    assert [halt.reason for halt in halts] == ["torn_tail"]


def test_tail_record_completed_inside_grace_is_applied() -> None:
    clock = Clock(1_000)
    writer = KernelWriter()
    writer.start()
    writer.seed(0, 0, 0)
    writer.corrupt_commit(2)
    mirror, halts = make_mirror(writer, clock=clock, torn_tail_grace_ns=500)
    mirror.drain(max_records=100)
    assert mirror.applied_seq == 1
    writer.put(2, Op.SEED_POSITION, packed=pack_scope(0, 0, BUY))
    clock.now += 10_000
    mirror.drain(max_records=100)
    assert halts == []
    assert mirror.applied_seq == 2


def test_unstable_slot_is_treated_as_in_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Churning:
        def __init__(self) -> None:
            self.calls = 0

        def unpack_from(self, view: Any, offset: int) -> tuple[int, ...]:
            self.calls += 1
            return (1, 17, 0, 0, 0, 0, 0, self.calls)

    clock = Clock(0)
    writer = KernelWriter()
    mirror, halts = make_mirror(writer, clock=clock, torn_tail_grace_ns=100)
    monkeypatch.setattr(ledger_mirror, "RECORD", _Churning())
    mirror.drain(max_records=10)
    assert halts == []
    clock.now = 100
    mirror.drain(max_records=10)
    assert [halt.reason for halt in halts] == ["torn_tail"]


@pytest.mark.parametrize("op", [0, 18, 99, -4])
def test_unknown_op_halts_with_reason(op: int) -> None:
    writer = KernelWriter()
    writer.start()
    writer.put(2, op)
    mirror, halts = make_mirror(writer)
    mirror.drain(max_records=100)
    assert [halt.reason for halt in halts] == ["unknown_op"]
    assert str(op) in halts[0].detail
    assert mirror.applied_seq == 1


def test_admission_above_limit_is_a_decision_mismatch() -> None:
    writer = KernelWriter()
    writer.start()
    writer.seed(0, 0, 0)
    writer.admit(0, 0, BUY, 11)
    mirror, halts = make_mirror(writer)
    mirror.drain(max_records=100)
    assert [halt.reason for halt in halts] == ["decision_mismatch"]
    assert "position limit" in halts[0].detail


def test_admission_without_seed_is_a_decision_mismatch() -> None:
    writer = KernelWriter()
    writer.start()
    writer.admit(0, 0, BUY, 1)
    mirror, halts = make_mirror(writer)
    mirror.drain(max_records=100)
    assert [halt.reason for halt in halts] == ["decision_mismatch"]


def test_admission_on_frozen_symbol_is_a_decision_mismatch() -> None:
    writer = KernelWriter()
    writer.start()
    writer.seed(0, 0, 0)
    writer.emit(Op.FREEZE, packed=pack_scope(0, 0, BUY))
    writer.admit(0, 0, BUY, 1)
    mirror, halts = make_mirror(writer)
    mirror.drain(max_records=100)
    assert [halt.reason for halt in halts] == ["decision_mismatch"]
    assert "froze" in halts[0].detail


def test_admission_after_unfreeze_is_accepted() -> None:
    writer = KernelWriter()
    writer.start()
    writer.seed(0, 0, 0)
    writer.emit(Op.FREEZE, packed=pack_scope(0, 0, BUY))
    writer.emit(Op.UNFREEZE, packed=pack_scope(0, 0, BUY))
    writer.admit(0, 0, BUY, 1)
    writer.checkpoint()
    mirror, halts = make_mirror(writer)
    mirror.drain(max_records=100)
    assert halts == []
    assert mirror.checkpoints_verified == 1


def test_transition_the_ledger_refuses_is_a_decision_mismatch() -> None:
    writer = KernelWriter()
    writer.start()
    writer.seed(0, 0, 0)
    order = writer.admit(0, 0, BUY, 1)
    writer.mark_sent(order)
    writer.emit(Op.REJECT_UNSENT, order, pack_scope(0, 0, BUY))
    mirror, halts = make_mirror(writer)
    mirror.drain(max_records=100)
    assert [halt.reason for halt in halts] == ["decision_mismatch"]


@pytest.mark.parametrize(
    ("packed", "fragment"),
    [
        (pack_scope(5, 0, BUY), "strategy index"),
        (pack_scope(0, 7, BUY), "symbol index"),
        ((1 << 50) | 1, "malformed"),
        (2, "malformed"),
    ],
)
def test_malformed_scope_is_a_bad_record(packed: int, fragment: str) -> None:
    writer = KernelWriter()
    writer.start()
    writer.seed(0, 0, 0)
    writer.emit(Op.ADMIT, 1, packed, 1)
    mirror, halts = make_mirror(writer)
    mirror.drain(max_records=100)
    assert [halt.reason for halt in halts] == ["bad_record"]
    assert fragment in halts[0].detail


def test_non_monotonic_order_id_is_a_bad_record() -> None:
    writer = KernelWriter()
    writer.start()
    writer.seed(0, 0, 0)
    writer.emit(Op.ADMIT, 5, pack_scope(0, 0, BUY), 1)
    writer.emit(Op.ADMIT, 5, pack_scope(0, 0, BUY), 1)
    mirror, halts = make_mirror(writer)
    mirror.drain(max_records=100)
    assert [halt.reason for halt in halts] == ["bad_record"]
    assert "order id" in halts[0].detail


def test_record_for_never_admitted_order_is_a_bad_record() -> None:
    writer = KernelWriter()
    writer.start()
    writer.emit(Op.MARK_SENT, 9, pack_scope(0, 0, BUY))
    mirror, halts = make_mirror(writer)
    mirror.drain(max_records=100)
    assert [halt.reason for halt in halts] == ["bad_record"]
    assert "unknown order id" in halts[0].detail


def test_deal_op_without_deal_id_is_a_bad_record() -> None:
    writer = KernelWriter()
    writer.start()
    writer.seed(0, 0, 0)
    order = writer.admit(0, 0, BUY, 2)
    writer.mark_sent(order)
    writer.emit(Op.OBSERVE_DEAL, order, pack_scope(0, 0, BUY), 1, 0)
    mirror, halts = make_mirror(writer)
    mirror.drain(max_records=100)
    assert [halt.reason for halt in halts] == ["bad_record"]


def test_epoch_start_after_first_record_is_a_bad_record() -> None:
    writer = KernelWriter()
    writer.start()
    writer.emit(Op.EPOCH_START, state=False)
    mirror, halts = make_mirror(writer)
    mirror.drain(max_records=100)
    assert [halt.reason for halt in halts] == ["bad_record"]
    assert "EPOCH_START" in halts[0].detail


def test_unknown_apply_outcome_resolved_as_applied_matches_checkpoint() -> None:
    writer = KernelWriter()
    writer.start()
    writer.seed(0, 0, 0)
    order = writer.admit(0, 0, BUY, 3)
    writer.mark_sent(order)
    deal = writer.observe(order, 3)
    writer.begin(order, deal)
    writer.emit(Op.FREEZE, packed=pack_scope(0, 0, BUY))
    key = (0, 0, BUY)
    writer.unapplied[key] -= 3
    writer.positions[(0, 0)] += 3
    writer.emit(Op.RESOLVE, order, pack_scope(0, 0, BUY), 1, deal)
    writer.emit(Op.UNFREEZE, packed=pack_scope(0, 0, BUY))
    writer.checkpoint()
    mirror, halts = make_mirror(writer)
    mirror.drain(max_records=100)
    assert halts == []
    assert mirror.checkpoints_verified == 1


def test_failed_apply_keeps_unapplied_quantity_and_matches_checkpoint() -> None:
    writer = KernelWriter()
    writer.start()
    writer.seed(0, 0, 0)
    order = writer.admit(0, 0, BUY, 3)
    writer.mark_sent(order)
    deal = writer.observe(order, 2)
    writer.begin(order, deal)
    writer.emit(Op.FAIL_APPLY, order, pack_scope(0, 0, BUY), 0, deal)
    writer.checkpoint()
    mirror, halts = make_mirror(writer)
    mirror.drain(max_records=100)
    assert halts == []
    assert mirror.checkpoints_verified == 1


def test_resolve_with_bad_outcome_is_a_bad_record() -> None:
    writer = KernelWriter()
    writer.start()
    writer.seed(0, 0, 0)
    order = writer.admit(0, 0, BUY, 3)
    writer.mark_sent(order)
    deal = writer.observe(order, 1)
    writer.emit(Op.RESOLVE, order, pack_scope(0, 0, BUY), 7, deal)
    mirror, halts = make_mirror(writer)
    mirror.drain(max_records=100)
    assert [halt.reason for halt in halts] == ["bad_record"]


def test_orphan_deal_freezes_symbol_and_is_replayed() -> None:
    writer = KernelWriter()
    writer.start()
    writer.seed(0, 0, 0)
    writer.emit(Op.ORPHAN, 0, pack_scope(0, 0, BUY), 2, 77)
    writer.emit(Op.ORPHAN, 0, pack_scope(0, ledger_mirror.UNKNOWN_IDX, BUY), 1, 78)
    mirror, halts = make_mirror(writer)
    mirror.drain(max_records=100)
    assert halts == []
    assert mirror.ledger.frozen("A", "X")


def test_late_record_for_reclaimed_order_is_ignored_and_map_stays_bounded() -> None:
    writer = KernelWriter()
    writer.start()
    writer.seed(0, 0, 0)
    first = writer.admit(0, 0, BUY, 1)
    writer.mark_sent(first)
    writer.terminal(first, 0)
    for _ in range(7):
        order = writer.admit(0, 0, BUY, 1)
        writer.mark_sent(order)
        writer.terminal(order, 0)
    writer.emit(Op.TERMINAL, first, pack_scope(0, 0, BUY), 0)
    writer.checkpoint()
    mirror, halts = make_mirror(writer, ledger_capacities={"order_capacity": 2})
    mirror.drain(max_records=1000)
    assert halts == []
    assert mirror.skipped_reclaimed == 1
    assert mirror.tracked_orders <= 5
    assert mirror.checkpoints_verified == 1


def test_drain_applies_at_most_max_records_per_call() -> None:
    writer = KernelWriter()
    writer.start()
    for _ in range(19):
        writer.emit(Op.UNFREEZE, packed=pack_scope(0, 0, BUY))
    mirror, halts = make_mirror(writer)
    assert mirror.drain(max_records=5) == 5
    assert mirror.applied_seq == 5
    assert mirror.drain(max_records=5) == 5
    assert mirror.applied_seq == 10
    assert mirror.drain(max_records=100) == 10
    assert mirror.drain(max_records=100) == 0
    assert halts == []


def test_drain_rejects_non_positive_batch() -> None:
    mirror, _ = make_mirror(KernelWriter())
    with pytest.raises(ValueError, match="max_records"):
        mirror.drain(max_records=0)


def test_lag_records_and_ns_are_exported_after_each_drain() -> None:
    writer = KernelWriter(step=1000)
    writer.start()
    for _ in range(9):
        writer.emit(Op.UNFREEZE, packed=pack_scope(0, 0, BUY))
    metrics = FakeMetrics()
    clock = Clock(100_000)
    mirror, _ = make_mirror(writer, clock=clock, metrics=metrics)
    mirror.drain(max_records=4)
    assert mirror.lag_records == 6
    assert mirror.lag_ns == 100_000 - 5 * 1000
    gauge = metrics.bus_consumer_lag.values
    assert gauge[(("consumer", "ledger_mirror"),)] == 6
    assert gauge[(("consumer", "ledger_mirror_ns"),)] == 95_000
    clock.now = 200_000
    mirror.drain(max_records=100)
    assert mirror.lag_records == 0
    assert mirror.lag_ns == 0
    assert gauge[(("consumer", "ledger_mirror"),)] == 0
    assert gauge[(("consumer", "ledger_mirror_ns"),)] == 0


def test_lag_records_counts_a_full_ring_of_unread_records() -> None:
    writer = KernelWriter(capacity=16)
    writer.start()
    for _ in range(15):
        writer.emit(Op.UNFREEZE, packed=pack_scope(0, 0, BUY))
    mirror, _ = make_mirror(writer)
    mirror.drain(max_records=1)
    assert mirror.lag_records == 15


def test_halt_sets_circuit_breaker_metric() -> None:
    writer = KernelWriter()
    writer.start()
    writer.put(2, 99)
    metrics = FakeMetrics()
    mirror, halts = make_mirror(writer, metrics=metrics)
    mirror.drain(max_records=10)
    assert len(halts) == 1
    assert metrics.circuit_breaker_state.values == {(("component", "ledger_mirror"),): 1}


def test_halt_callback_failure_is_retried_until_delivered() -> None:
    writer = KernelWriter()
    writer.start()
    writer.put(2, 99)
    calls: list[HaltRequest] = []

    def flaky(request: HaltRequest) -> None:
        calls.append(request)
        if len(calls) == 1:
            raise RuntimeError("storm guard unavailable")

    mirror = LedgerMirror(RingJournalSource(writer.buffer), CONFIG, flaky, clock=Clock(), metrics=lambda: None)
    mirror.drain(max_records=10)
    assert len(calls) == 1
    assert mirror.halted
    mirror.drain(max_records=10)
    assert len(calls) == 2
    mirror.drain(max_records=10)
    mirror.drain(max_records=10)
    assert len(calls) == 2
    assert calls[0] == calls[1]


def test_rearm_starts_a_fresh_epoch_after_halt() -> None:
    writer = KernelWriter()
    writer.start()
    writer.put(2, 99)
    metrics = FakeMetrics()
    mirror, halts = make_mirror(writer, metrics=metrics)
    mirror.drain(max_records=10)
    assert mirror.halted
    writer.buffer[:] = bytes(len(writer.buffer))
    fresh = KernelWriter(buffer=writer.buffer, capacity=writer.capacity)
    clean_lifecycle(fresh)
    mirror.rearm()
    assert not mirror.halted
    assert mirror.applied_seq == 0
    assert metrics.circuit_breaker_state.values == {(("component", "ledger_mirror"),): 0}
    assert mirror.drain(max_records=1000) == fresh.seq
    assert len(halts) == 1
    assert mirror.checkpoints_verified == 4


def test_second_failure_after_halt_does_not_request_another_halt() -> None:
    writer = KernelWriter()
    writer.start()
    writer.put(2, 99)
    writer.put(3, 98)
    mirror, halts = make_mirror(writer)
    mirror.drain(max_records=10)
    mirror.drain(max_records=10)
    assert len(halts) == 1
    assert halts[0].seq == 2


def test_halt_latch_ignores_repeat_requests() -> None:
    writer = KernelWriter()
    writer.start()
    writer.put(2, 99)
    mirror, halts = make_mirror(writer)
    mirror.drain(max_records=10)
    mirror._halt_now("gap", "later failure", 9)
    assert len(halts) == 1
    assert mirror.halt_request is halts[0]
    assert halts[0].reason == "unknown_op"


def test_ring_source_rejects_tiny_buffer() -> None:
    with pytest.raises(ValueError, match="2 slots"):
        RingJournalSource(bytearray(RECORD_BYTES))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"account": ""},
        {"strategies": ()},
        {"symbols": ("",)},
        {"symbols": tuple(f"S{index}" for index in range(0xFFFF))},
    ],
)
def test_mirror_config_validation_rejects_bad_tables(kwargs: dict[str, Any]) -> None:
    base: dict[str, Any] = {
        "account": "A",
        "strategies": ("s0",),
        "symbols": ("X",),
        "account_limit": 1,
        "strategy_limit": 1,
    }
    with pytest.raises(ValueError):
        MirrorConfig(**{**base, **kwargs})


def test_mirror_config_limit_overrides_apply_per_pair() -> None:
    config = MirrorConfig("A", ("s0",), ("X",), 10, 20, {(0, 0): (3, 4)})
    assert config.limits(0, 0) == (3, 4)
    assert config.limits(0, 1) == (10, 20)


def test_pack_scope_rejects_out_of_range_fields() -> None:
    with pytest.raises(ValueError, match="range"):
        pack_scope(1 << 16, 0, 0)
    with pytest.raises(ValueError, match="range"):
        pack_scope(0, 0, 2)


def test_recheck_after_writer_finishes_commit_during_lookahead():
    mirror, halts = make_mirror(KernelWriter())
    writer = KernelWriter()
    writer.start()
    writer.seed(0, 0, 0)
    mirror.rearm(RingJournalSource(writer.buffer))
    assert mirror._hole_check(1) == ledger_mirror._IDLE
    assert mirror._torn(1) == ledger_mirror._IDLE
    mirror._deliver_halt()
    assert not halts
