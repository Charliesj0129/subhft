"""Fourth P0 review: escalation joins a pending boot run, stops with the system, and is refused after stop."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hft_platform.execution.auto_recovery import RESULT_ARMED
from hft_platform.execution.positions import PositionStore
from hft_platform.risk.storm_guard import StormGuard
from tests.unit.test_auto_recovery import FakeBroker, FakeTime, Trade, _coordinator

SYSTEM_SRC = Path(__file__).resolve().parents[2] / "src" / "hft_platform" / "services" / "system.py"


@pytest.fixture
def guard(monkeypatch: pytest.MonkeyPatch) -> StormGuard:
    monkeypatch.setenv("HFT_STORMGUARD_HALT_COOLDOWN_S", "0")
    monkeypatch.setenv("HFT_STORMGUARD_DE_ESCALATE_N", "1")
    return StormGuard()


@pytest.mark.asyncio
async def test_escalate_before_the_boot_run_arms_joins_it_without_a_second_run(guard):
    coordinator = _coordinator(FakeBroker(), PositionStore(), guard, FakeTime())
    assert guard.boot_recovery_hold is True

    assert coordinator.escalate("UNKNOWN_TERMINAL_HOLD") is True

    assert coordinator._escalation_task is None
    assert coordinator._running is False


@pytest.mark.asyncio
async def test_stop_cancels_a_running_escalation_task(guard):
    broker = FakeBroker()
    coordinator = _coordinator(broker, PositionStore(), guard, FakeTime())
    assert (await coordinator.run_attempt()).result == RESULT_ARMED
    broker.open.append(Trade("W1"))
    assert coordinator.escalate("UNKNOWN_TERMINAL_HOLD") is True
    task = coordinator._escalation_task

    coordinator.stop()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()
    assert broker.cancelled == []


@pytest.mark.asyncio
async def test_escalate_after_stop_is_refused_and_starts_nothing(guard):
    coordinator = _coordinator(FakeBroker(), PositionStore(), guard, FakeTime())
    assert (await coordinator.run_attempt()).result == RESULT_ARMED
    coordinator.stop()

    assert coordinator.escalate("UNKNOWN_TERMINAL_HOLD") is False

    assert coordinator._escalation_task is None
    assert coordinator.armed is True
    assert guard.boot_recovery_hold is False


def test_stop_async_stops_auto_recovery_before_the_order_drain():
    source = SYSTEM_SRC.read_text()
    body = source[source.index("    async def stop_async(self):") :]

    assert body.index("_recovery.stop()") < body.index("self.order_adapter.drain_and_cancel()")
