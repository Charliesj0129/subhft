"""An orphaned fill is on disk from the moment it arrives: a crash, which skips persist(), must not lose it."""

import asyncio
import os
from unittest.mock import MagicMock, patch

import pytest

from hft_platform.execution import fill_dlq
from hft_platform.execution.fill_dlq import OrphanedFillDLQ
from hft_platform.execution.fill_identity import fill_dedup_key
from hft_platform.execution.positions import PositionStore
from hft_platform.execution.router import ExecutionRouter
from tests.unit.test_roadmap_unit04_retry_safety import _fill


def _open(tmp_path, max_size: int = 1000) -> OrphanedFillDLQ:
    """A queue as boot opens it. Dropping the previous one without persist() is the crash."""
    dlq = OrphanedFillDLQ(max_size=max_size, persist_path=str(tmp_path / "fills"))
    dlq.load()
    return dlq


def _ids(dlq: OrphanedFillDLQ) -> list[str]:
    return [fill.fill_id for fill in [*dlq._overflow_evicted, *dlq._queue]]


def test_a_fill_that_just_arrived_survives_a_crash(tmp_path):
    dlq = _open(tmp_path)
    dlq.add(_fill("one"))
    dlq.add(_fill("two"))
    assert _ids(_open(tmp_path)) == ["one", "two"]


def test_a_fill_that_found_its_owner_does_not_come_back_after_a_crash(tmp_path):
    dlq = _open(tmp_path)
    dlq.add(_fill("owned"))
    dlq.add(_fill("waiting"))
    resolved, _ = dlq.retry(lambda fill: "strategy" if fill.fill_id == "owned" else "UNKNOWN")
    dlq.settle(resolved[0])
    after = _open(tmp_path)
    assert _ids(after) == ["waiting"]
    assert after._unparsed_rows == []


def test_a_resolved_fill_that_could_not_be_applied_survives_a_crash(tmp_path):
    dlq = _open(tmp_path)
    dlq.add(_fill("again"))
    resolved, _ = dlq.retry(lambda _fill: "strategy")
    dlq.add(resolved[0])
    assert _ids(_open(tmp_path)) == ["again"]


def test_a_crash_between_the_main_file_and_the_arrivals_does_not_double_a_fill(tmp_path):
    dlq = _open(tmp_path)
    dlq.add(_fill("one"))
    with patch.object(OrphanedFillDLQ, "_clear_arrivals"):
        dlq.persist()
    assert _ids(_open(tmp_path)) == ["one"]


def test_a_row_cut_short_by_a_crash_is_kept_and_later_fills_are_not_lost(tmp_path):
    dlq = _open(tmp_path)
    dlq.add(_fill("one"))
    arrivals = tmp_path / "fills.arrivals"
    arrivals.write_bytes(arrivals.read_bytes() + b'\n{"fill_id": "to')
    after = _open(tmp_path)
    after.add(_fill("two"))
    last = _open(tmp_path)
    assert _ids(last) == ["one", "two"]
    assert last._unparsed_rows == [b'{"fill_id": "to']


def test_a_full_disk_keeps_the_fill_in_memory(tmp_path):
    dlq = _open(tmp_path)
    with patch.object(OrphanedFillDLQ, "_append_arrivals", side_effect=OSError("no space left")):
        dlq.add(_fill("one"))
    assert dlq.count == 1
    assert dlq.persist() == (1, 0)


def test_a_held_fill_is_still_held_after_a_crash(tmp_path):
    dlq = _open(tmp_path)
    dlq.hold_for_reconciliation(_fill("held"))
    assert _open(tmp_path).pending_reconciliation_count == 1


def test_drained_fills_do_not_come_back_after_a_crash(tmp_path):
    dlq = _open(tmp_path)
    dlq.add(_fill("drained"))
    dlq.drain()
    assert _ids(_open(tmp_path)) == []


def test_an_evicted_fill_is_written_once(tmp_path):
    dlq = _open(tmp_path, max_size=1)
    for name in ("one", "two", "three"):
        dlq.add(_fill(name))
    assert _ids(_open(tmp_path, max_size=1)) == ["one", "two", "three"]


def test_a_clean_shutdown_after_a_crash_leaves_only_the_waiting_fills(tmp_path):
    dlq = _open(tmp_path)
    dlq.add(_fill("owned"))
    dlq.add(_fill("waiting"))
    resolved, _ = dlq.retry(lambda fill: "strategy" if fill.fill_id == "owned" else "UNKNOWN")
    dlq.settle(resolved[0])
    after = _open(tmp_path)
    assert after.persist() == (1, 0)
    assert len((tmp_path / "fills").read_bytes().splitlines()) == 1


def test_arrival_does_not_wait_for_the_disk_and_sync_makes_it_durable(tmp_path):
    dlq = _open(tmp_path)
    with patch("hft_platform.execution.fill_dlq.os.fsync", wraps=os.fsync) as fsync:
        dlq.add(_fill("one"))
        assert fsync.call_count == 0
        dlq.sync()
        assert fsync.call_count == 2
        dlq.sync()
        assert fsync.call_count == 2


@pytest.mark.asyncio
async def test_the_running_router_syncs_a_new_orphan(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    dlq = _open(tmp_path)
    monkeypatch.setattr(fill_dlq, "_dlq", dlq)
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {}, MagicMock(), MagicMock())
    dlq.add(_fill("one"))
    router.running = True
    naps = iter([None, None])

    async def _sleep(_seconds: float) -> None:
        if next(naps, "end") == "end":
            router.running = False

    with patch("hft_platform.execution.router.asyncio.sleep", _sleep):
        await router._periodic_dlq_retry_ticks()
    assert dlq.needs_sync is False


def _router(tmp_path, monkeypatch, store) -> ExecutionRouter:
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {"O1": "S:1"}, store, MagicMock())
    monkeypatch.setattr(router.normalizer, "_resolve_strategy_id", lambda _raw: "S")
    return router


@pytest.fixture(params=["recover_fill_gaps", "_retry_orphaned_fills"])
def apply(request):
    return lambda router: getattr(router, request.param)()


def _orphans(tmp_path, monkeypatch, *names: str) -> OrphanedFillDLQ:
    dlq = _open(tmp_path)
    monkeypatch.setattr(fill_dlq, "_dlq", dlq)
    for name in names:
        dlq.add(_fill(name))
    return dlq


@pytest.mark.asyncio
async def test_a_crash_before_the_position_changed_keeps_the_fill(tmp_path, monkeypatch, apply):
    """Each entry is what a restart would find, had the process died at the start of that application."""
    store = PositionStore()
    on_fill, found = store.on_fill, []

    def _die_here(fill):
        found.append((fill.fill_id, _ids(_open(tmp_path))))
        return on_fill(fill)

    monkeypatch.setattr(type(store), "on_fill", lambda _self, fill: _die_here(fill))
    _orphans(tmp_path, monkeypatch, "one", "two")
    await apply(_router(tmp_path, monkeypatch, store))
    assert found == [("one", ["one", "two"]), ("two", ["two"])]
    assert _ids(_open(tmp_path)) == []


@pytest.mark.asyncio
async def test_the_dedup_key_is_not_saved_while_the_fill_still_waits_on_disk(tmp_path, monkeypatch, apply):
    """The other order loses the fill: the restarted book lacks it and the saved key refuses the replay."""
    router = _router(tmp_path, monkeypatch, PositionStore())
    register, found = router._register_fill_dedup_key, []
    monkeypatch.setattr(
        router, "_register_fill_dedup_key", lambda key: (found.append(_ids(_open(tmp_path))), register(key))
    )
    _orphans(tmp_path, monkeypatch, "one")
    await apply(router)
    assert found == [[]]


@pytest.mark.asyncio
async def test_a_fill_the_restored_book_contains_is_not_applied_again(tmp_path, monkeypatch, apply):
    """The crash came after a checkpoint with the fill, before the queue file and the dedup file said so."""
    before = PositionStore()
    before.begin_applied_fill_log(0)
    before.on_fill(_fill("one"))
    store = PositionStore()
    with store._fill_lock:
        store._restore_applied_fills_locked(before.applied_fill_log())
    dlq = _orphans(tmp_path, monkeypatch, "one")
    await apply(_router(tmp_path, monkeypatch, store))
    assert store.positions == {}
    assert dlq.count == 0
    assert _ids(_open(tmp_path)) == []


@pytest.mark.asyncio
async def test_a_duplicate_leaves_the_queue_on_disk_too(tmp_path, monkeypatch, apply):
    router = _router(tmp_path, monkeypatch, PositionStore())
    router._seen_fill_ids[fill_dedup_key(_fill("one"))] = None
    _orphans(tmp_path, monkeypatch, "one")
    await apply(router)
    assert _ids(_open(tmp_path)) == []


def test_a_shutdown_while_a_fill_is_being_applied_writes_it(tmp_path):
    dlq = _open(tmp_path)
    dlq.add(_fill("one"))
    dlq.retry(lambda _fill: "strategy")
    assert dlq.persist() == (1, 0)
    assert _ids(_open(tmp_path)) == ["one"]


def test_a_held_fill_replaces_its_unmarked_row(tmp_path):
    dlq = _open(tmp_path)
    dlq.add(_fill("one"))
    resolved, _ = dlq.retry(lambda _fill: "strategy")
    dlq.hold_for_reconciliation(resolved[0])
    after = _open(tmp_path)
    assert (_ids(after), after.pending_reconciliation_count) == (["one"], 1)
    assert dlq.persist() == (1, 0)
