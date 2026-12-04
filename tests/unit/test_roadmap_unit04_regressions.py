"""Regression tests for preservation of orphaned execution fills."""

import pytest

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import Side
from hft_platform.execution.fill_dlq import OrphanedFillDLQ


def _fill(order_id: str) -> FillEvent:
    return FillEvent(
        fill_id=order_id,
        account_id="test-account",
        order_id=order_id,
        strategy_id="UNKNOWN",
        symbol="TEST",
        side=Side.BUY,
        qty=1,
        price=1_000_000,
        fee=0,
        tax=0,
        ingest_ts_ns=1,
        match_ts_ns=1,
    )


def test_dlq_invalid_capacity_zero_fails_closed(tmp_path):
    with pytest.raises(ValueError, match="max_size must be positive"):
        OrphanedFillDLQ(max_size=0, persist_path=str(tmp_path / "dlq"))


def test_dlq_retry_resolver_failure_preserves_all_fills(tmp_path):
    dlq = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq"))
    fills = [_fill("one"), _fill("two"), _fill("three")]
    for fill in fills:
        dlq.add(fill)

    def resolve(fill):
        if fill.order_id == "two":
            raise ValueError("resolver failed")
        return "strategy"

    with pytest.raises(ValueError, match="resolver failed"):
        dlq.retry(resolve)
    assert dlq.count == 3
    assert dlq.drain() == fills
    assert all(fill.strategy_id == "UNKNOWN" for fill in fills)


def test_dlq_retry_reentrant_add_preserves_new_fill(tmp_path):
    dlq = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq"))
    original, added = _fill("one"), _fill("two")
    dlq.add(original)

    def resolve(_fill_event):
        dlq.add(added)
        return "strategy"

    with pytest.raises(RuntimeError, match="changed during resolution"):
        dlq.retry(resolve)
    assert dlq.drain() == [original, added]
    assert original.strategy_id == "UNKNOWN"


def test_dlq_load_over_capacity_preserves_older_fills_on_repersist(tmp_path):
    path = str(tmp_path / "dlq")
    original = OrphanedFillDLQ(max_size=3, persist_path=path)
    for name in ("one", "two", "three"):
        original.add(_fill(name))
    assert original.persist() == (3, 0)

    reloaded = OrphanedFillDLQ(max_size=2, persist_path=path)
    assert reloaded.load() == (3, 0)
    assert reloaded.persist() == (3, 0)

    check = OrphanedFillDLQ(max_size=3, persist_path=path)
    assert check.load() == (3, 0)
    assert [fill.order_id for fill in check.drain()] == ["one", "two", "three"]
