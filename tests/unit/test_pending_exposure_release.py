"""Bounded capture release and exact reclaimed-orphan exit for the pending-exposure ledger core."""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Callable
from dataclasses import fields
from typing import Any

import pytest

from hft_platform.risk import pending_exposure as pending
from hft_platform.risk.pending_exposure import ExposureError, PendingExposureLedger

DATE = "2026-12-04"
LIMIT = 10


class OwnerLoop:
    def __init__(self) -> None:
        self.ready: deque[tuple[Callable[..., Any], tuple[Any, ...]]] = deque()

    def call_soon(self, callback: Callable[..., Any], *args: Any) -> None:
        self.ready.append((callback, args))

    def run_ready(self) -> int:
        calls = 0
        while self.ready:
            callback, args = self.ready.popleft()
            callback(*args)
            calls += 1
        return calls


@pytest.fixture
def owner_loop(monkeypatch: pytest.MonkeyPatch) -> OwnerLoop:
    loop = OwnerLoop()
    monkeypatch.setattr(pending.asyncio, "get_running_loop", lambda: loop)
    return loop


def admit_key(book: PendingExposureLedger, scope: tuple, qty: int = 1) -> tuple[tuple, dict]:
    record = book.admit(scope, qty, LIMIT, LIMIT)
    return (*scope, record["order_id"]), record


def populated(rows: int) -> PendingExposureLedger:
    book = PendingExposureLedger()
    for index in range(rows):
        symbol = f"X{index}"
        book.set_strategy_position("s", symbol, 0)
        book.set_position("a", "s", symbol, 0)
        key, _ = admit_key(book, ("a", "s", symbol, "BUY"))
        book.ack(key, str(index), trade_date=DATE)
    return book


def reclaimed_orphan_book() -> tuple[PendingExposureLedger, list[dict], tuple, tuple, int]:
    book = PendingExposureLedger(order_capacity=1, reclaimed_alias_capacity=1)
    records = [book.set_strategy_position("s", "X", 0), book.set_position("a", "s", "X", 0)]
    first, record = admit_key(book, ("a", "s", "X", "BUY"))
    records.extend((record, book.ack(first, "old", trade_date=DATE), book.observe_deal(first, "d1", 1)))
    begin = book.begin_apply(first, "d1")
    assert begin is not None
    records.extend((begin, book.finish_apply(first, "d1", begin["seq"]), book.terminal(first, 1)))
    second, record = admit_key(book, ("a", "s", "X", "BUY"))
    records.extend((record, book.ack(second, "recent", trade_date=DATE), book.terminal(second, 0)))
    current, record = admit_key(book, ("a", "s", "X", "BUY"))
    records.append(record)
    orphan = book.observe_alias_deal(DATE, "old", "a", "X", "d1", 1)
    assert orphan is not None
    records.append(orphan)
    return book, records, first, current, orphan["seq"]


def test_abandoned_packet_stream_releases_capture_through_owner_loop(owner_loop: OwnerLoop) -> None:
    stream = populated(200).capture().packets()
    assert next(stream)
    assert not owner_loop.ready
    del stream
    assert len(owner_loop.ready) == 1
    disposal = owner_loop.ready[0][0].__self__
    assert owner_loop.run_ready() > 1
    assert not disposal._levels


def test_closed_packet_stream_ends_iteration_and_close_is_idempotent() -> None:
    stream = populated(20).capture().packets()
    first = next(stream)
    assert 0 < len(first) <= pending.HANDOFF_CHUNK
    stream.close()
    stream.close()
    assert next(stream, None) is None
    assert list(stream) == []


def test_exhausted_packet_stream_schedules_release_once(owner_loop: OwnerLoop) -> None:
    stream = populated(50).capture().packets()
    packets = list(stream)
    assert packets and all(len(packet) <= pending.HANDOFF_CHUNK for packet in packets[:-1])
    assert len(owner_loop.ready) == 1
    stream.close()
    del stream
    assert len(owner_loop.ready) == 1


def test_release_step_frees_at_most_one_budget_of_rows_per_callback(
    owner_loop: OwnerLoop, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pending, "RELEASE_CHUNK", 1)
    capture = populated(5).capture()
    stream = capture.packets()
    stream.close()
    assert len(owner_loop.ready) == 1
    assert owner_loop.run_ready() >= len(fields(capture))


def test_release_without_event_loop_drops_rows_without_scheduling() -> None:
    stream = populated(20).capture().packets()
    stream.close()
    assert next(stream, None) is None


def test_reclaimed_orphan_exit_keeps_positions_and_never_rebooks_the_deal() -> None:
    book, _, first, current, incident = reclaimed_orphan_book()
    assert book.frozen("a", "X")
    book.resolve_reclaimed_orphan(incident, "d1", first, 1)
    assert not book.frozen("a", "X")
    assert book.position("a", "s", "X") == book.strategy_position("s", "X") == 1
    assert book.sums("a", "s", "X", "BUY") == (1, 0)
    assert book.observe_deal(first, "d1", 1) is None
    assert not book.deals
    book.terminal(current, 0)
    newest, _ = admit_key(book, ("a", "s", "X", "BUY"))
    assert newest[4] == 4 and first[4] not in book._order_ids


@pytest.mark.parametrize(
    "key",
    [
        None,
        ("a", "s", "X", "BUY"),
        ("a", "s", "X", "HOLD", 1),
        ("a", "s", "X", "BUY", True),
        ("a", "s", "X", "BUY", 0),
        ("a", "s", "X", "BUY", -1),
        ("a", "s", "X", "BUY", "1"),
        ("", "s", "X", "BUY", 1),
    ],
)
def test_reclaimed_orphan_exit_rejects_malformed_identity_without_side_effects(key: Any) -> None:
    book, _, _, _, incident = reclaimed_orphan_book()
    before = book.snapshot()
    seq = book.seq
    with pytest.raises(ExposureError):
        book.resolve_reclaimed_orphan(incident, "d1", key, 1)
    assert book.snapshot() == before
    assert book.seq == seq
    assert book.frozen("a", "X")


@pytest.mark.parametrize("token", ["1", 1.0, None, True])
def test_reclaimed_orphan_exit_rejects_non_integer_incident_token(token: Any) -> None:
    book, _, first, _, _ = reclaimed_orphan_book()
    before = book.snapshot()
    with pytest.raises(ExposureError):
        book.resolve_reclaimed_orphan(token, "d1", first, 1)
    assert book.snapshot() == before
    assert book.frozen("a", "X")


def test_reclaimed_orphan_exit_survives_snapshot_restart_and_clears_only_that_freeze() -> None:
    book, _, first, _, incident = reclaimed_orphan_book()
    other = book.orphan("a", "Y", "stray", 1)
    assert other is not None
    checkpoint = json.loads(json.dumps(book.snapshot()))
    restored = PendingExposureLedger.replay([], snapshot=checkpoint)
    assert restored._scope_counts == {(None, "X"): 1, (None, "Y"): 1}
    restored.resolve_reclaimed_orphan(incident, "d1", first, 1)
    assert restored._scope_counts == {(None, "Y"): 1}
    with pytest.raises(ExposureError, match="unresolved recovery incidents"):
        restored.complete_recovery()
    assert restored.position("a", "s", "X") == 1
    assert restored._deal_slots == 1
    assert set(restored._orphans) == {"stray"}


@pytest.mark.parametrize("tamper", ["qty", "account", "deal", "incident"])
def test_replay_rejects_tampered_reclaimed_orphan_resolution(tamper: str) -> None:
    book, records, first, _, incident = reclaimed_orphan_book()
    resolution = json.loads(json.dumps(book.resolve_reclaimed_orphan(incident, "d1", first, 1)))
    args = resolution["args"]
    if tamper == "qty":
        args[3] = 2
    elif tamper == "account":
        args[2][0] = "other"
    elif tamper == "deal":
        args[1] = "wrong"
    else:
        args[0] -= 1
    with pytest.raises(ExposureError, match="invalid journal transition"):
        PendingExposureLedger.replay(
            [*json.loads(json.dumps(records)), resolution], order_capacity=1, reclaimed_alias_capacity=1
        )
