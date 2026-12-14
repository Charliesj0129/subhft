"""Execution orphan retries and order mapping recovery."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import Side
from hft_platform.execution.fill_dlq import OrphanedFillDLQ
from hft_platform.execution.normalizer import RawExecEvent
from hft_platform.execution.router import ExecutionRouter


def _fill(name):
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


def test_fill_identity_distinguishes_accounts_with_equal_broker_fields():
    from dataclasses import replace

    from hft_platform.execution.router import fill_dedup_key

    first = _fill("same")
    second = replace(first, account_id="other")
    assert fill_dedup_key(first) != fill_dedup_key(second)
    assert fill_dedup_key(first) == fill_dedup_key(replace(first))


def test_legacy_v2_identity_replay_remains_duplicate(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    fill = _fill("same")
    old_key = f"v2|{fill.symbol}|{fill.order_id}|{fill.side}|{fill.price}|{fill.qty}|{fill.match_ts_ns}|{fill.fill_id}"
    (tmp_path / "dedup").write_text(f'"{old_key}"\n')
    router = ExecutionRouter(
        MagicMock(), asyncio.Queue(), {}, MagicMock(), MagicMock(), default_account_id_provider=lambda: fill.account_id
    )
    assert router._is_legacy_fill_duplicate(fill)


@pytest.mark.asyncio
async def test_gap_recovery_does_not_guess_between_strategies_for_same_account_symbol(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    dlq = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq"))
    dlq.add(_fill("one"))
    store = MagicMock()
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {}, store, MagicMock())
    checkpoint = {"positions": {"test:alpha:TEST": {"symbol": "TEST"}, "test:beta:TEST": {"symbol": "TEST"}}}
    with (
        patch("hft_platform.execution.fill_dlq.get_orphaned_fill_dlq", return_value=dlq),
        patch("hft_platform.execution.checkpoint.PositionCheckpointWriter.load_checkpoint", return_value=checkpoint),
        patch.object(router.normalizer, "_resolve_strategy_id", return_value="UNKNOWN"),
        patch.object(router, "_maybe_persist_fill_dedup"),
    ):
        result = await router.recover_fill_gaps(checkpoint_path="synthetic")
        assert result == {"resolved": 0, "unresolved": 1, "skipped_dedup": 0}
        assert dlq.count == 1
        store.on_fill.assert_not_called()


@pytest.mark.asyncio
async def test_gap_recovery_does_not_assign_another_accounts_checkpoint_strategy(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    dlq = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq"))
    dlq.add(_fill("one"))
    store = MagicMock()
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {}, store, MagicMock())
    checkpoint = {"positions": {"other:alpha:TEST": {"symbol": "TEST"}}}
    with (
        patch("hft_platform.execution.fill_dlq.get_orphaned_fill_dlq", return_value=dlq),
        patch("hft_platform.execution.checkpoint.PositionCheckpointWriter.load_checkpoint", return_value=checkpoint),
        patch.object(router.normalizer, "_resolve_strategy_id", return_value="UNKNOWN"),
        patch.object(router, "_maybe_persist_fill_dedup"),
    ):
        result = await router.recover_fill_gaps(checkpoint_path="synthetic")
        assert result == {"resolved": 0, "unresolved": 1, "skipped_dedup": 0}
        assert dlq.count == 1
        store.on_fill.assert_not_called()


@pytest.mark.asyncio
async def test_gap_recovery_does_not_guess_from_unique_checkpoint_candidate(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    dlq = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq"))
    dlq.add(_fill("one"))
    store = MagicMock()
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {}, store, MagicMock())
    checkpoint = {"positions": {"test:alpha:TEST": {"symbol": "TEST"}}}
    with (
        patch("hft_platform.execution.fill_dlq.get_orphaned_fill_dlq", return_value=dlq),
        patch("hft_platform.execution.checkpoint.PositionCheckpointWriter.load_checkpoint", return_value=checkpoint),
        patch.object(router.normalizer, "_resolve_strategy_id", return_value="UNKNOWN"),
        patch.object(router, "_maybe_persist_fill_dedup"),
    ):
        result = await router.recover_fill_gaps(checkpoint_path="synthetic")
        assert result == {"resolved": 0, "unresolved": 1, "skipped_dedup": 0}
        assert dlq.count == 1
        store.on_fill.assert_not_called()


@pytest.mark.asyncio
async def test_retry_applies_matching_ids_from_distinct_accounts_once_each(tmp_path, monkeypatch):
    from dataclasses import replace

    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    dlq = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq"))
    original = _fill("one")
    for fill in (original, replace(original, account_id="other"), replace(original)):
        dlq.add(fill)
    store = MagicMock()
    store.on_fill_async = AsyncMock(return_value=None)
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {}, store, MagicMock())
    with (
        patch("hft_platform.execution.fill_dlq.get_orphaned_fill_dlq", return_value=dlq),
        patch.object(router.normalizer, "_resolve_strategy_id", return_value="strategy"),
        patch.object(router, "_maybe_persist_fill_dedup"),
    ):
        await router._retry_orphaned_fills()
        assert [call.args[0].account_id for call in store.on_fill_async.await_args_list] == ["test", "other"]
        assert dlq.count == 0


@pytest.mark.asyncio
async def test_concurrent_retry_applies_one_fill_only_once(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    dlq = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq"))
    dlq.add(_fill("one"))
    started = asyncio.Event()
    release = asyncio.Event()
    turn = asyncio.Event()
    store = MagicMock()

    async def apply(_fill_event):
        started.set()
        await release.wait()

    store.on_fill_async = AsyncMock(side_effect=apply)
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {}, store, MagicMock())
    with (
        patch("hft_platform.execution.fill_dlq.get_orphaned_fill_dlq", return_value=dlq),
        patch.object(router.normalizer, "_resolve_strategy_id", return_value="strategy"),
        patch.object(router, "_maybe_persist_fill_dedup"),
    ):
        first = asyncio.create_task(router._retry_orphaned_fills())
        await asyncio.wait_for(started.wait(), timeout=1)
        second = asyncio.create_task(router._retry_orphaned_fills())
        asyncio.get_running_loop().call_soon(turn.set)
        await asyncio.wait_for(turn.wait(), timeout=1)
        try:
            assert store.on_fill_async.await_count == 1
        finally:
            release.set()
            results = await asyncio.gather(first, second, return_exceptions=True)
        assert results == [None, None]
        assert dlq.count == 0


@pytest.mark.asyncio
async def test_order_id_backfill_retries_orphans_without_waiting_for_more_events(tmp_path, monkeypatch):
    from hft_platform.execution.normalizer import RawExecEvent

    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {}, MagicMock(), MagicMock())
    router.raw_queue.put_nowait(RawExecEvent(topic="order", data={}, ingest_ts_ns=1))
    retry = AsyncMock()
    with (
        patch("hft_platform.execution.fill_dlq._dlq", OrphanedFillDLQ(persist_path=str(tmp_path / "dlq"))) as dlq,
        patch.object(router, "_backfill_order_id_map", return_value=True),
        patch.object(router.normalizer, "normalize_order", return_value=None),
        patch.object(router, "_retry_orphaned_fills", retry),
    ):
        dlq.add(_fill("one"))
        task = asyncio.create_task(router.run())
        try:
            await asyncio.wait_for(router.raw_queue.join(), timeout=1)
        finally:
            task.cancel()
            await task
        retry.assert_awaited_once()


@pytest.mark.asyncio
async def test_retry_large_orphan_backlog_is_bounded_and_reaches_later_fills(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    dlq = OrphanedFillDLQ(max_size=300, persist_path=str(tmp_path / "dlq"))
    for index in range(260):
        dlq.add(_fill(str(index)))
    store = MagicMock()
    store.on_fill_async = AsyncMock(return_value=None)
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {}, store, MagicMock())

    def resolve(raw):
        return "strategy" if raw.data["ordno"] == "259" else "UNKNOWN"

    with (
        patch("hft_platform.execution.fill_dlq.get_orphaned_fill_dlq", return_value=dlq),
        patch.object(router.normalizer, "_resolve_strategy_id", side_effect=resolve) as resolver,
        patch.object(router, "_maybe_persist_fill_dedup"),
    ):
        await router._retry_orphaned_fills()
        assert resolver.call_count == 128
        store.on_fill_async.assert_not_awaited()
        await router._retry_orphaned_fills()
        assert resolver.call_count == 256
        store.on_fill_async.assert_not_awaited()
        await router._retry_orphaned_fills()
        assert store.on_fill_async.await_count == 1
        assert store.on_fill_async.await_args.args[0].order_id == "259"
        assert dlq.count == 259


@pytest.mark.asyncio
async def test_idle_router_retries_pending_orphans_without_new_events(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    dlq = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq"))
    dlq.add(_fill("one"))
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {}, MagicMock(), MagicMock())
    waiting = asyncio.Event()
    tick = asyncio.Event()
    retried = asyncio.Event()

    async def timer(_seconds):
        waiting.set()
        await tick.wait()
        tick.clear()

    async def retry():
        retried.set()

    with (
        patch("hft_platform.execution.fill_dlq._dlq", dlq),
        patch("hft_platform.execution.router.asyncio.sleep", side_effect=timer),
        patch.object(router, "_retry_orphaned_fills", side_effect=retry),
    ):
        task = asyncio.create_task(router.run())
        try:
            await asyncio.wait_for(waiting.wait(), timeout=1)
            tick.set()
            await asyncio.wait_for(retried.wait(), timeout=1)
        finally:
            task.cancel()
            await task
        assert retried.is_set()


@pytest.mark.asyncio
async def test_real_backfill_retries_only_after_mapping_changes(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {"OLDORD": "strategy:42"}, MagicMock(), MagicMock())
    dlq = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq"))
    dlq.add(SimpleNamespace(symbol="TEST"))
    ack = RawExecEvent("order", {"order": {"ordno": "OLDORD", "id": "NEWID"}}, 1)
    retry = AsyncMock()
    with (
        patch("hft_platform.execution.fill_dlq._dlq", dlq),
        patch.object(router.normalizer, "normalize_order", return_value=None),
        patch.object(router, "_retry_orphaned_fills", retry),
    ):
        task = asyncio.create_task(router.run())
        try:
            router.raw_queue.put_nowait(ack)
            await asyncio.wait_for(router.raw_queue.join(), timeout=1)
            assert router._order_id_map["NEWID"] == "strategy:42"
            retry.assert_awaited_once()
            router.raw_queue.put_nowait(ack)
            await asyncio.wait_for(router.raw_queue.join(), timeout=1)
            retry.assert_awaited_once()
        finally:
            task.cancel()
            await task


def test_rotation_retains_and_rotates_unresolved_fills(tmp_path):
    dlq = OrphanedFillDLQ(max_size=300, persist_path=str(tmp_path / "dlq"))
    fills = [SimpleNamespace(symbol="TEST", strategy_id="UNKNOWN", index=i) for i in range(260)]
    for fill in fills:
        dlq.add(fill)
    calls = []

    def resolver(fill):
        calls.append(fill.index)
        return "strategy" if fill.index == 259 else "UNKNOWN"

    found, unresolved = dlq.retry(resolver)
    assert not found and len(calls) == 128
    assert unresolved == fills[128:] + fills[:128]
    found, unresolved = dlq.retry(resolver)
    assert not found and len(calls) == 256
    assert unresolved == fills[256:] + fills[:256]
    found, unresolved = dlq.retry(resolver)
    assert [fill.index for fill in found] == [259]
    assert len(unresolved) == 259 and all(fill.index != 259 for fill in unresolved)


def test_rotation_keeps_queue_if_resolver_raises(tmp_path):
    dlq = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq"))
    fills = [SimpleNamespace(symbol="TEST", strategy_id="UNKNOWN", index=i) for i in range(3)]
    for fill in fills:
        dlq.add(fill)

    def fail(fill):
        if fill.index == 1:
            raise ValueError("broken resolver")
        return "strategy"

    with pytest.raises(ValueError):
        dlq.retry(fail)
    assert dlq.drain() == fills
    assert [fill.strategy_id for fill in fills] == ["UNKNOWN"] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
async def test_gap_recovery_retains_failed_fill_pending_reconciliation_after_restart(tmp_path, monkeypatch, partial):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    dlq = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq"))
    failed = _fill("failed")
    dlq.add(failed)
    dlq.add(_fill("healthy"))
    net_qty = 0

    def apply(fill):
        nonlocal net_qty
        if fill.fill_id == "failed":
            net_qty += int(partial)
            raise RuntimeError("position apply uncertain")
        net_qty += 1

    store = SimpleNamespace(on_fill=MagicMock(side_effect=apply))
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {}, store, MagicMock())
    with (
        patch("hft_platform.execution.fill_dlq.get_orphaned_fill_dlq", return_value=dlq),
        patch.object(router.normalizer, "_resolve_strategy_id", return_value="strategy"),
        patch.object(router, "_maybe_persist_fill_dedup"),
    ):
        result = await router.recover_fill_gaps()
        assert result == {"resolved": 1, "unresolved": 1, "skipped_dedup": 0}
        assert dlq.count == 1
        assert net_qty == 1 + int(partial)
        from hft_platform.execution.router import fill_dedup_key

        assert fill_dedup_key(failed) not in router._seen_fill_ids
        assert await router.recover_fill_gaps() == {"resolved": 0, "unresolved": 1, "skipped_dedup": 0}
        assert dlq.persist() == (1, 0)
    restored = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq"))
    assert restored.load() == (1, 0)
    with (
        patch("hft_platform.execution.fill_dlq.get_orphaned_fill_dlq", return_value=restored),
        patch.object(router.normalizer, "_resolve_strategy_id", return_value="strategy"),
    ):
        assert await router.recover_fill_gaps() == {"resolved": 0, "unresolved": 1, "skipped_dedup": 0}
        await router._retry_orphaned_fills()
    assert store.on_fill.call_count == 2
    assert restored.count == 1
    assert net_qty == 1 + int(partial)
