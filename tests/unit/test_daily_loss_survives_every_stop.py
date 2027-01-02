"""Today's loss is on disk after a stop, a kill, a day roll, a soft limit and a full disk."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import textwrap
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hft_platform.core import timebase
from hft_platform.risk import daily_loss_state
from hft_platform.services import system as system_module
from tests.unit.test_graceful_shutdown import _make_system_with_mocks
from tests.unit.test_risk_tick_does_not_wait_for_the_disk import (
    WAIT_S,
    _background_save,
    _tick,
    disk,
    system,
    validator,
)

__all__ = ["disk", "system", "validator"]

DAY_NS = 86_400 * 1_000_000_000


def _saved() -> dict:
    document = daily_loss_state.load()
    assert document is not None
    return document["validator"]


@pytest.fixture
def engine(validator):
    """An assembled system with the real validator, after the boot read."""
    built = _make_system_with_mocks()
    built.risk_engine = SimpleNamespace(validators=[validator], running=True)
    built.exec_service.counted_fills = lambda: []
    built._restore_daily_loss_state()
    return built


def _lose_while_draining(engine, validator, pnl: int) -> None:
    async def _drain() -> int:
        validator.record_pnl("R47", pnl)
        return 1

    engine.exec_service.stop = _drain


@pytest.mark.asyncio
async def test_a_loss_booked_while_stopping_is_there_at_the_next_boot(engine, validator, disk):
    await _tick(engine)
    _lose_while_draining(engine, validator, -10_000)
    await engine.stop_async()
    assert _saved()["accumulated"] == {"R47": -10_000}


@pytest.mark.asyncio
async def test_a_stop_waits_for_the_background_save_and_then_writes_the_newest(engine, validator, disk):
    await _tick(engine)
    disk.free.clear()
    validator.record_pnl("R47", -10_000)
    await _tick(engine)
    _lose_while_draining(engine, validator, -20_000)
    order: list[dict] = []
    engine.exec_service.flush_fill_dedup = AsyncMock()
    engine.exec_service.persist_fill_dedup = lambda: order.append(_saved()["accumulated"])
    stop = asyncio.create_task(engine.stop_async())
    done, _ = await asyncio.wait({stop}, timeout=0.2)
    assert not done
    disk.free.set()
    await asyncio.wait_for(stop, WAIT_S)
    assert disk.saved == [0, -10_000, -30_000]
    assert order == [{"R47": -30_000}], "the dedup window was saved before the loss"
    assert disk.most_at_once == 1
    assert _saved()["accumulated"] == {"R47": -30_000}


@pytest.mark.asyncio
async def test_overlapping_stops_write_once_and_one_at_a_time(engine, validator, disk):
    await _tick(engine)
    validator.record_pnl("R47", -10_000)
    await asyncio.gather(engine.stop_async(), engine.stop_async(), engine.stop_async())
    assert disk.saved == [0, -10_000]
    assert disk.most_at_once == 1


@pytest.mark.asyncio
async def test_a_stop_before_the_boot_read_leaves_the_saved_loss_alone(validator, disk):
    validator.record_pnl("R47", -10_000)
    daily_loss_state.save({"validator": validator.export_state(), "latch_published": False})
    engine = _make_system_with_mocks()
    engine.risk_engine = SimpleNamespace(validators=[type(validator)(validator.config)], running=True)
    await engine.stop_async()
    assert _saved()["accumulated"] == {"R47": -10_000}


@pytest.mark.asyncio
@pytest.mark.parametrize("full", [True, False], ids=["disk_full", "disk_stuck"])
async def test_a_stop_that_cannot_write_says_so_and_ends(engine, validator, disk, module_log_sink, full):
    logs = module_log_sink(system_module)
    await _tick(engine)
    engine._DAILY_LOSS_SAVE_OVERDUE_S = WAIT_S if full else 0.05
    if full:
        disk.error = OSError("ENOSPC")
    else:
        disk.free.clear()
    validator.record_pnl("R47", -10_000)
    await asyncio.wait_for(engine.stop_async(), WAIT_S)
    lost = [entry for entry in logs if entry["event"] == "daily_loss_state_not_saved_at_shutdown"]
    assert [entry["accumulated"] for entry in lost] == [{"R47": -10_000}]
    assert _saved()["accumulated"] == {}


@pytest.mark.asyncio
async def test_a_frozen_interpreter_does_not_use_up_the_time_a_stop_gives_the_save(
    engine, validator, disk, module_log_sink
):
    """A full order listing holds the GIL for up to 21 s (THESHOW 2026-12-22), longer than the whole limit."""
    logs = module_log_sink(system_module)
    await _tick(engine)
    engine._DAILY_LOSS_SAVE_OVERDUE_S = 1.0
    disk.free.clear()
    disk.started.clear()
    validator.record_pnl("R47", -10_000)
    stop = asyncio.create_task(engine.stop_async())
    assert await asyncio.to_thread(disk.started.wait, WAIT_S)
    call_returned = threading.Event()
    threading.Timer(1.5, call_returned.set).start()
    assert call_returned.wait(WAIT_S), "the event loop is frozen here, longer than the limit"
    asyncio.get_running_loop().call_later(0.05, disk.free.set)
    await asyncio.wait_for(stop, WAIT_S)
    assert [entry for entry in logs if entry["event"] == "daily_loss_state_not_saved_at_shutdown"] == []
    assert _saved()["accumulated"] == {"R47": -10_000}


@pytest.mark.asyncio
async def test_a_cancelled_tick_does_not_let_an_older_save_land_last(system, validator, disk):
    disk.free.clear()
    tick = asyncio.create_task(system._sync_manual_latches())
    assert await asyncio.to_thread(disk.started.wait, WAIT_S)
    tick.cancel()
    await asyncio.wait({tick})
    validator.record_pnl("R47", -10_000)
    newer = asyncio.create_task(system._sync_manual_latches())
    done, _ = await asyncio.wait({newer}, timeout=0.2)
    assert not done
    disk.free.set()
    await asyncio.wait_for(newer, WAIT_S)
    assert disk.most_at_once == 1
    assert _saved()["accumulated"] == {"R47": -10_000}


@pytest.mark.asyncio
async def test_a_soft_limit_that_starts_during_a_background_save_is_on_disk_before_the_tick_goes_on(
    system, validator, disk
):
    await _tick(system)
    disk.free.clear()
    validator.record_pnl("R47", -140_000_000)
    await _tick(system)
    validator.soft_limit_active = True
    tick = asyncio.create_task(system._sync_manual_latches())
    done, _ = await asyncio.wait({tick}, timeout=0.2)
    assert not done
    disk.free.set()
    await asyncio.wait_for(tick, WAIT_S)
    assert _saved()["soft_limit_active"] is True
    assert _saved()["accumulated"] == {"R47": -140_000_000}


@pytest.mark.asyncio
async def test_a_day_roll_during_a_background_save_ends_with_the_new_day_on_disk(system, validator, disk, monkeypatch):
    await _tick(system)
    disk.free.clear()
    validator.record_pnl("R47", -10_000)
    await _tick(system)
    before = validator.export_state()["boundary_ns"]
    now = timebase.now_ns
    monkeypatch.setattr(timebase, "now_ns", lambda: now() + DAY_NS)
    validator.roll_daily_boundary()
    tick = asyncio.create_task(system._sync_manual_latches())
    done, _ = await asyncio.wait({tick}, timeout=0.2)
    assert not done
    disk.free.set()
    await asyncio.wait_for(tick, WAIT_S)
    assert disk.saved == [0, -10_000, 0]
    assert _saved()["boundary_ns"] == before + DAY_NS
    assert _saved()["accumulated"] == {}


@pytest.mark.asyncio
async def test_a_full_disk_keeps_the_last_good_file_and_recovers_by_itself(system, validator, disk):
    await _tick(system)
    disk.error = OSError("ENOSPC")
    validator.record_pnl("R47", -10_000)
    await _tick(system)
    await _background_save(system)
    assert _saved()["accumulated"] == {}
    validator.soft_limit_active = True
    await _tick(system)
    assert _saved()["soft_limit_active"] is False
    disk.error = None
    await _tick(system)
    assert _saved()["accumulated"] == {"R47": -10_000}
    assert _saved()["soft_limit_active"] is True


def test_a_kill_in_the_middle_of_a_save_leaves_the_previous_file_readable(tmp_path):
    path = tmp_path / "daily_loss_state.json"
    program = textwrap.dedent(
        """
        import os, signal, sys
        from pathlib import Path
        from hft_platform.risk import daily_loss_state
        path = Path(sys.argv[1])
        daily_loss_state.save({"validator": {"accumulated": {"R47": -1}}}, path)
        os.fsync = lambda fd: os.kill(os.getpid(), signal.SIGKILL)
        daily_loss_state.save({"validator": {"accumulated": {"R47": -2}}}, path)
        """
    )
    ended = subprocess.run([sys.executable, "-c", program, str(path)], env=dict(os.environ), timeout=120, check=False)
    assert ended.returncode == -signal.SIGKILL
    assert daily_loss_state.load(path) == {"validator": {"accumulated": {"R47": -1}}}
