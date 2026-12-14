"""Fills whose position application failed stay held in the DLQ pending reconciliation."""

import asyncio
import json
from contextlib import ExitStack
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import Side
from hft_platform.execution.fill_dlq import OrphanedFillDLQ
from hft_platform.execution.router import ExecutionRouter, fill_dedup_key

MARKER_KEY = "_pending_reconciliation"


class _Interrupted(BaseException):
    """Stands in for any BaseException other than cancellation."""


def _fill(name: str) -> FillEvent:
    return FillEvent(
        fill_id=name,
        account_id="test",
        order_id=name,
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


def _rows(path) -> list[dict]:
    return [json.loads(line) for line in path.read_bytes().splitlines() if line]


def test_retry_leaves_a_held_fill_unresolved_without_calling_the_resolver(tmp_path):
    dlq = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq"))
    held = _fill("held")
    ordinary = _fill("ordinary")
    dlq.hold_for_reconciliation(held)
    dlq.add(ordinary)
    seen_by_resolver = []

    def resolver(fill):
        seen_by_resolver.append(fill.fill_id)
        return "strategy"

    resolved, still_orphaned = dlq.retry(resolver)

    assert seen_by_resolver == ["ordinary"]
    assert resolved == [ordinary]
    assert still_orphaned == [held]
    assert held.strategy_id == "UNKNOWN"
    assert dlq.count == 1
    assert dlq.pending_reconciliation_count == 1


def test_held_fill_is_loaded_back_held_after_restart(tmp_path):
    path = tmp_path / "dlq"
    dlq = OrphanedFillDLQ(persist_path=str(path))
    dlq.hold_for_reconciliation(_fill("held"))
    dlq.add(_fill("ordinary"))

    assert dlq.persist() == (2, 0)
    assert {row["fill_id"]: row.get(MARKER_KEY) for row in _rows(path)} == {"held": True, "ordinary": None}

    restored = OrphanedFillDLQ(persist_path=str(path))
    assert restored.load() == (2, 0)
    resolved, still_orphaned = restored.retry(lambda fill: "strategy")

    assert [fill.fill_id for fill in resolved] == ["ordinary"]
    assert [fill.fill_id for fill in still_orphaned] == ["held"]
    assert restored.pending_reconciliation_count == 1


def test_rows_without_the_marker_load_as_ordinary_retryable_fills(tmp_path):
    path = tmp_path / "dlq"
    legacy_row = {**asdict(_fill("legacy")), "side": int(Side.BUY)}
    path.write_text(json.dumps(legacy_row) + "\n")

    dlq = OrphanedFillDLQ(persist_path=str(path))
    assert dlq.load() == (1, 0)
    resolved, still_orphaned = dlq.retry(lambda fill: "strategy")

    assert [fill.fill_id for fill in resolved] == ["legacy"]
    assert still_orphaned == []
    assert dlq.pending_reconciliation_count == 0


def test_row_with_a_non_boolean_marker_is_retained_verbatim_and_not_loaded(tmp_path):
    path = tmp_path / "dlq"
    row = {**asdict(_fill("odd")), "side": int(Side.BUY), MARKER_KEY: "yes"}
    path.write_text(json.dumps(row) + "\n")

    dlq = OrphanedFillDLQ(persist_path=str(path))

    assert dlq.load() == (0, 1)
    assert dlq.count == 0
    assert dlq.persist() == (0, 1)
    assert _rows(path) == [row]


def test_overflow_evicted_held_fill_keeps_its_marker_on_disk_and_after_restart(tmp_path):
    path = tmp_path / "dlq"
    dlq = OrphanedFillDLQ(max_size=1, persist_path=str(path))
    dlq.hold_for_reconciliation(_fill("held"))
    dlq.add(_fill("newer"))

    assert [(row["fill_id"], row.get(MARKER_KEY)) for row in _rows(path)] == [("held", True)]
    assert dlq.persist() == (2, 0)
    assert {row["fill_id"]: row.get(MARKER_KEY) for row in _rows(path)} == {"held": True, "newer": None}

    restored = OrphanedFillDLQ(persist_path=str(path))
    assert restored.load() == (2, 0)
    resolved, still_orphaned = restored.retry(lambda fill: "strategy")

    assert [fill.fill_id for fill in resolved] == ["newer"]
    assert [fill.fill_id for fill in still_orphaned] == ["held"]


def test_drain_leaves_held_fills_queued_and_persistable(tmp_path):
    path = tmp_path / "dlq"
    dlq = OrphanedFillDLQ(persist_path=str(path))
    held = _fill("held")
    ordinary = _fill("ordinary")
    dlq.add(ordinary)
    dlq.hold_for_reconciliation(held)

    assert dlq.drain() == [ordinary]
    assert dlq.count == 1
    assert dlq.pending_reconciliation_count == 1
    assert dlq.persist() == (1, 0)
    assert [(row["fill_id"], row[MARKER_KEY]) for row in _rows(path)] == [("held", True)]


def _router(store) -> ExecutionRouter:
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {}, store, MagicMock())
    router.metrics = MagicMock()
    return router


def _recovery_context(router, dlq) -> ExitStack:
    stack = ExitStack()
    stack.enter_context(patch("hft_platform.execution.fill_dlq.get_orphaned_fill_dlq", return_value=dlq))
    stack.enter_context(patch.object(router.normalizer, "_resolve_strategy_id", return_value="strategy"))
    stack.enter_context(patch.object(router, "_maybe_persist_fill_dedup"))
    return stack


@pytest.mark.parametrize("failing_index", [0, 1, 2], ids=["first", "middle", "last"])
@pytest.mark.parametrize("mutate_before_raise", [False, True], ids=["before_mutation", "after_mutation"])
@pytest.mark.asyncio
async def test_recover_fill_gaps_holds_the_failed_fill_and_applies_the_rest(
    tmp_path, monkeypatch, failing_index, mutate_before_raise
):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    dlq = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq"))
    fills = [_fill(f"fill{index}") for index in range(3)]
    for fill in fills:
        dlq.add(fill)
    failing = fills[failing_index]
    calls: list[str] = []
    net_qty = {"value": 0}

    def on_fill(fill):
        calls.append(fill.fill_id)
        if fill is failing:
            net_qty["value"] += int(mutate_before_raise)
            raise RuntimeError("store down")
        net_qty["value"] += 1

    router = _router(SimpleNamespace(on_fill=on_fill))
    expected_qty = 2 + int(mutate_before_raise)
    with _recovery_context(router, dlq):
        first = await router.recover_fill_gaps()
        assert first == {"resolved": 2, "unresolved": 1, "skipped_dedup": 0}
        assert calls == [fill.fill_id for fill in fills]
        assert dlq.count == 1
        assert dlq.pending_reconciliation_count == 1
        assert fill_dedup_key(failing) not in router._seen_fill_ids
        for fill in fills:
            if fill is not failing:
                assert fill_dedup_key(fill) in router._seen_fill_ids

        assert await router.recover_fill_gaps() == {"resolved": 0, "unresolved": 1, "skipped_dedup": 0}
        assert dlq.persist() == (1, 0)

    restored = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq"))
    assert restored.load() == (1, 0)
    with _recovery_context(router, restored):
        assert await router.recover_fill_gaps() == {"resolved": 0, "unresolved": 1, "skipped_dedup": 0}
        await router._retry_orphaned_fills()

    assert calls == [fill.fill_id for fill in fills]
    assert net_qty["value"] == expected_qty
    assert restored.count == 1
    assert restored.pending_reconciliation_count == 1


@pytest.mark.parametrize("failing_index", [0, 1, 2], ids=["first", "middle", "last"])
@pytest.mark.asyncio
async def test_recover_fill_gaps_holds_the_failed_fill_when_error_reporting_raises(
    tmp_path, monkeypatch, failing_index
):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    dlq = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq"))
    fills = [_fill(f"fill{index}") for index in range(3)]
    for fill in fills:
        dlq.add(fill)
    failing = fills[failing_index]
    calls: list[str] = []

    def on_fill(fill):
        calls.append(fill.fill_id)
        if fill is failing:
            raise RuntimeError("store down")

    router = _router(SimpleNamespace(on_fill=on_fill))
    router.metrics.execution_router_errors_total.inc.side_effect = RuntimeError("metrics down")
    remaining = fills[failing_index + 1 :]
    with _recovery_context(router, dlq):
        with pytest.raises(RuntimeError, match="metrics down"):
            await router.recover_fill_gaps()

        assert calls == [fill.fill_id for fill in fills[: failing_index + 1]]
        assert dlq.pending_reconciliation_count == 1
        assert dlq.count == 1 + len(remaining)

        healthy: list[str] = []
        router.position_store = SimpleNamespace(on_fill=lambda fill: healthy.append(fill.fill_id))
        result = await router.recover_fill_gaps()

    assert result == {"resolved": len(remaining), "unresolved": 1, "skipped_dedup": 0}
    assert healthy == [fill.fill_id for fill in remaining]
    assert dlq.count == 1


def test_holding_the_same_fill_twice_keeps_one_queued_copy(tmp_path):
    dlq = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq"))
    fill = _fill("held")

    dlq.hold_for_reconciliation(fill)
    dlq.hold_for_reconciliation(fill)

    assert dlq.count == 1
    assert dlq.pending_reconciliation_count == 1


def _queued_dlq(tmp_path, count: int):
    dlq = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq"))
    fills = [_fill(f"fill{index}") for index in range(count)]
    for fill in fills:
        dlq.add(fill)
    return dlq, fills


@pytest.mark.parametrize("error_type", [asyncio.CancelledError, _Interrupted])
@pytest.mark.parametrize("failing_index", [0, 1, 2], ids=["first", "middle", "last"])
@pytest.mark.asyncio
async def test_recover_fill_gaps_holds_the_interrupted_fill_before_the_interruption_propagates(
    tmp_path, monkeypatch, failing_index, error_type
):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    dlq, fills = _queued_dlq(tmp_path, 3)
    calls: list[str] = []

    def on_fill(fill):
        calls.append(fill.fill_id)
        if fill is fills[failing_index]:
            raise error_type()

    router = _router(SimpleNamespace(on_fill=on_fill))
    remaining = fills[failing_index + 1 :]
    with _recovery_context(router, dlq):
        with pytest.raises(error_type):
            await router.recover_fill_gaps()

        assert calls == [fill.fill_id for fill in fills[: failing_index + 1]]
        assert dlq.pending_reconciliation_count == 1
        assert dlq.count == 1 + len(remaining)
        assert fill_dedup_key(fills[failing_index]) not in router._seen_fill_ids

        healthy: list[str] = []
        router.position_store = SimpleNamespace(on_fill=lambda fill: healthy.append(fill.fill_id))
        result = await router.recover_fill_gaps()

    assert result == {"resolved": len(remaining), "unresolved": 1, "skipped_dedup": 0}
    assert healthy == [fill.fill_id for fill in remaining]
    assert dlq.count == 1
    assert dlq.pending_reconciliation_count == 1


@pytest.mark.parametrize(
    "error",
    [RuntimeError("store down"), asyncio.CancelledError(), _Interrupted()],
    ids=["runtime_error", "cancelled", "interrupted"],
)
@pytest.mark.parametrize("failing_index", [0, 1, 2], ids=["first", "middle", "last"])
@pytest.mark.asyncio
async def test_retry_orphaned_fills_holds_the_failed_fill_and_keeps_the_rest_queued(
    tmp_path, monkeypatch, failing_index, error
):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    dlq, fills = _queued_dlq(tmp_path, 3)
    calls: list[str] = []

    async def apply(fill):
        calls.append(fill.fill_id)
        if fill is fills[failing_index]:
            raise error

    router = _router(SimpleNamespace(on_fill_async=AsyncMock(side_effect=apply)))
    remaining = fills[failing_index + 1 :]
    with _recovery_context(router, dlq):
        with pytest.raises(type(error)):
            await router._retry_orphaned_fills()

        assert calls == [fill.fill_id for fill in fills[: failing_index + 1]]
        assert fill_dedup_key(fills[failing_index]) not in router._seen_fill_ids
        for fill in fills[:failing_index]:
            assert fill_dedup_key(fill) in router._seen_fill_ids
        assert dlq.pending_reconciliation_count == 1
        assert dlq.count == 1 + len(remaining)

        healthy = AsyncMock(return_value=None)
        router.position_store = SimpleNamespace(on_fill_async=healthy)
        await router._retry_orphaned_fills()

    assert [call.args[0] for call in healthy.await_args_list] == remaining
    assert dlq.count == 1
    assert dlq.pending_reconciliation_count == 1


@pytest.mark.asyncio
async def test_retry_orphaned_fills_returns_every_fill_to_the_dlq_when_it_fails_before_apply(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    dlq, fills = _queued_dlq(tmp_path, 3)
    store = SimpleNamespace(on_fill_async=AsyncMock(return_value=None))
    router = _router(store)
    with (
        _recovery_context(router, dlq),
        patch.object(router, "_resolve_order_key_for_fill", side_effect=RuntimeError("lookup down")),
    ):
        with pytest.raises(RuntimeError, match="lookup down"):
            await router._retry_orphaned_fills()

    assert store.on_fill_async.await_count == 0
    assert dlq.count == 3
    assert dlq.pending_reconciliation_count == 0
    assert all(fill_dedup_key(fill) not in router._seen_fill_ids for fill in fills)


@pytest.mark.asyncio
async def test_retry_orphaned_fills_does_not_requeue_an_applied_fill_when_publishing_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    dlq, fills = _queued_dlq(tmp_path, 3)
    store = SimpleNamespace(on_fill_async=AsyncMock(return_value=None))
    router = _router(store)
    router.bus.publish_many_nowait.side_effect = RuntimeError("bus down")
    with _recovery_context(router, dlq):
        with pytest.raises(RuntimeError, match="bus down"):
            await router._retry_orphaned_fills()

    assert store.on_fill_async.await_count == 1
    assert fill_dedup_key(fills[0]) in router._seen_fill_ids
    assert dlq.count == 2
    assert dlq.pending_reconciliation_count == 0


@pytest.mark.asyncio
async def test_retry_orphaned_fills_holds_fills_the_store_cannot_apply_and_stops_retrying_them(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    dlq, fills = _queued_dlq(tmp_path, 2)
    router = _router(SimpleNamespace())
    with (
        _recovery_context(router, dlq),
        patch("hft_platform.execution.router.logger") as router_logger,
    ):
        await router._retry_orphaned_fills()
        resolver_calls_after_first = router.normalizer._resolve_strategy_id.call_count
        await router._retry_orphaned_fills()
        resolver_calls_after_second = router.normalizer._resolve_strategy_id.call_count

    assert resolver_calls_after_first == 2
    assert resolver_calls_after_second == resolver_calls_after_first
    assert dlq.count == 2
    assert dlq.pending_reconciliation_count == 2
    assert [call.args[0] for call in router_logger.error.call_args_list] == [
        "retry_orphaned_fill_store_cannot_apply"
    ] * 2
    assert all(fill_dedup_key(fill) not in router._seen_fill_ids for fill in fills)
