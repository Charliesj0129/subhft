"""THESHOW 2026-12-30: the stop and kill-switch checks of a tick waited seconds for the daily-loss file."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest
import pytest_asyncio

from hft_platform.risk import daily_loss_state, manual_latches
from hft_platform.risk.storm_guard import StormGuard
from hft_platform.risk.validators import DailyLossLimitValidator
from hft_platform.services import system as system_module
from hft_platform.services.system import HFTSystem

WAIT_S = 10


class Disk:
    """``daily_loss_state.save`` that can be held, and records what it was given."""

    def __init__(self) -> None:
        self.real_save = daily_loss_state.save
        self.free = threading.Event()
        self.free.set()
        self.started = threading.Event()
        self.saved: list[int] = []
        self.running = 0
        self.most_at_once = 0
        self.error: Exception | None = None

    def save(self, document: dict) -> None:
        self.running += 1
        self.most_at_once = max(self.most_at_once, self.running)
        self.started.set()
        try:
            if not self.free.wait(WAIT_S):
                raise TimeoutError("the test never released the disk")
            if self.error is not None:
                raise self.error
            self.real_save(document)
            self.saved.append(document["validator"]["accumulated"].get("R47", 0))
        finally:
            self.running -= 1


@pytest_asyncio.fixture
async def disk(monkeypatch):
    """Async, so the disk is released before the event loop closes: the loop waits for the thread that saves."""
    held = Disk()
    monkeypatch.setattr(daily_loss_state, "save", held.save)
    yield held
    held.free.set()


@pytest.fixture
def validator() -> DailyLossLimitValidator:
    return DailyLossLimitValidator(
        {"global_defaults": {}, "intraday_pnl": {"hard_limit_ntd": 15000, "soft_limit_ntd": 14000}}
    )


@pytest.fixture
def system(validator) -> HFTSystem:
    engine = object.__new__(HFTSystem)
    engine.storm_guard = StormGuard()
    engine.risk_engine = SimpleNamespace(validators=[validator])
    return engine


async def _tick(system: HFTSystem) -> None:
    await asyncio.wait_for(system._sync_manual_latches(), WAIT_S / 2)


async def _background_save(system: HFTSystem) -> None:
    await asyncio.wait_for(asyncio.wait({system._daily_loss_save}), WAIT_S)


@pytest.mark.asyncio
async def test_a_fill_does_not_hold_the_tick_while_the_disk_is_slow(system, validator, disk):
    await _tick(system)
    disk.free.clear()
    validator.record_pnl("R47", -10_000)
    await _tick(system)
    assert disk.saved == [0]
    disk.free.set()
    await _background_save(system)
    assert daily_loss_state.load()["validator"]["accumulated"] == {"R47": -10_000}


@pytest.mark.asyncio
async def test_fills_during_a_slow_save_are_written_after_it_and_never_overtaken(system, validator, disk):
    await _tick(system)
    disk.free.clear()
    for _ in range(4):
        validator.record_pnl("R47", -10_000)
        await _tick(system)
    disk.free.set()
    await _background_save(system)
    await _tick(system)
    await _background_save(system)
    assert disk.saved == [0, -10_000, -40_000]
    assert disk.most_at_once == 1
    assert daily_loss_state.load()["validator"]["accumulated"] == {"R47": -40_000}


@pytest.mark.asyncio
async def test_a_daily_stop_is_on_disk_before_the_tick_goes_on(system, validator, disk):
    await _tick(system)
    disk.free.clear()
    disk.started.clear()
    validator.record_pnl("R47", -10_000)
    await _tick(system)
    validator.halt_triggered = True
    validator._halt_reason = "DAILY_LOSS_LIMIT"
    tick = asyncio.create_task(system._sync_manual_latches())
    done, _ = await asyncio.wait({tick}, timeout=0.2)
    assert not done
    disk.free.set()
    await asyncio.wait_for(tick, WAIT_S)
    assert daily_loss_state.load()["validator"]["halt_triggered"] is True
    assert daily_loss_state.load()["latch_published"] is True
    assert manual_latches.active() == {"daily_loss": "DAILY_LOSS_LIMIT"}
    assert disk.most_at_once == 1


@pytest.mark.asyncio
async def test_a_failed_background_save_is_logged_and_retried(system, validator, disk, module_log_sink):
    logs = module_log_sink(system_module)
    await _tick(system)
    disk.error = OSError("ENOSPC")
    validator.record_pnl("R47", -10_000)
    await _tick(system)
    await _background_save(system)
    assert [entry["error"] for entry in logs if entry["event"] == "daily_loss_state_write_failed"] == ["ENOSPC"]
    disk.error = None
    await _tick(system)
    await _background_save(system)
    assert daily_loss_state.load()["validator"]["accumulated"] == {"R47": -10_000}


@pytest.mark.asyncio
async def test_a_save_that_does_not_end_is_reported(system, validator, disk, module_log_sink):
    logs = module_log_sink(system_module)
    await _tick(system)
    disk.free.clear()
    validator.record_pnl("R47", -10_000)
    await _tick(system)
    system._DAILY_LOSS_SAVE_OVERDUE_S = 0.0
    await _tick(system)
    assert [entry["log_level"] for entry in logs if entry["event"] == "daily_loss_state_write_overdue"] == ["error"]
