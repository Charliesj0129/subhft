"""Coverage tests for hft_platform.ops.autonomy_monitor: loop, cooldown fall-through, margin, heartbeat."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from hft_platform.contracts.strategy import StormGuardState
from hft_platform.ops import autonomy_monitor as am
from hft_platform.ops.autonomy_monitor import AutonomyMonitor
from hft_platform.ops.margin_monitor import MarginCheckResult

NOW_NS = 10_000_000_000_000


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    state = {"now": NOW_NS}
    monkeypatch.setattr(am.timebase, "now_ns", lambda: state["now"])
    return state


@pytest.fixture
def fake_logger(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    logger = MagicMock()
    monkeypatch.setattr(am, "logger", logger)
    return logger


def _build(
    *,
    state: StormGuardState = StormGuardState.NORMAL,
    reasons: list[str] | None = None,
    reduce_only_active: bool = False,
    **kwargs: Any,
) -> tuple[AutonomyMonitor, SimpleNamespace, SimpleNamespace]:
    storm_guard = SimpleNamespace(state=state, trigger_halt=MagicMock())
    degrade = SimpleNamespace(reduce_only_active=reduce_only_active, enter_reduce_only_async=AsyncMock())
    inputs = SimpleNamespace(reduce_only_reasons=lambda: list(reasons or []))
    monitor = AutonomyMonitor(storm_guard, degrade, inputs, **kwargs)
    return monitor, storm_guard, degrade


class _Loop:
    """Stands in for the module's asyncio handle: sleep counts and then stops the monitor."""

    def __init__(self, monitor: AutonomyMonitor, sleeps_allowed: int) -> None:
        self.monitor = monitor
        self.sleeps = 0
        self.sleeps_allowed = sleeps_allowed
        self.CancelledError = asyncio.CancelledError
        self.create_task = asyncio.create_task

    async def sleep(self, _delay: float) -> None:
        self.sleeps += 1
        if self.sleeps >= self.sleeps_allowed:
            self.monitor._running = False


@pytest.mark.asyncio
async def test_loop_executes_decisions_then_cools_them_down(
    monkeypatch: pytest.MonkeyPatch, clock: dict[str, int], fake_logger: MagicMock
) -> None:
    monitor, _guard, degrade = _build(reasons=["rss_unhealthy"])
    monkeypatch.setattr(am, "asyncio", _Loop(monitor, sleeps_allowed=2))
    monitor._running = True

    await monitor._monitor_loop()

    degrade.enter_reduce_only_async.assert_awaited_once_with(reason="rss_unhealthy")
    assert monitor._cooldowns == {"rss_unhealthy": NOW_NS}


@pytest.mark.asyncio
async def test_loop_propagates_cancellation_without_logging_an_error(
    monkeypatch: pytest.MonkeyPatch, clock: dict[str, int], fake_logger: MagicMock
) -> None:
    monitor, _guard, _degrade = _build()

    def cancelled(self: AutonomyMonitor) -> list:
        raise asyncio.CancelledError

    monkeypatch.setattr(AutonomyMonitor, "_evaluate", cancelled)
    monitor._running = True

    with pytest.raises(asyncio.CancelledError):
        await monitor._monitor_loop()

    fake_logger.error.assert_not_called()


@pytest.mark.asyncio
async def test_loop_logs_an_evaluation_failure_and_keeps_running(
    monkeypatch: pytest.MonkeyPatch, clock: dict[str, int], fake_logger: MagicMock
) -> None:
    monitor, _guard, _degrade = _build()

    def broken(self: AutonomyMonitor) -> list:
        raise RuntimeError("signal read failed")

    monkeypatch.setattr(AutonomyMonitor, "_evaluate", broken)
    monkeypatch.setattr(am, "asyncio", _Loop(monitor, sleeps_allowed=2))
    monitor._running = True

    await monitor._monitor_loop()

    assert fake_logger.error.call_count == 2
    fake_logger.error.assert_called_with("autonomy_monitor_error", error="signal read failed")


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["ok", "error"])
async def test_margin_ok_or_error_triggers_nothing(clock: dict[str, int], action: str) -> None:
    dispatcher = MagicMock(notify_margin_critical=AsyncMock(), notify_margin_warning=AsyncMock())
    margin = SimpleNamespace(check=AsyncMock(return_value=MarginCheckResult(0.1, action, 10, 100)))
    monitor, _guard, degrade = _build(margin_monitor=margin, notification_dispatcher=dispatcher)

    await monitor._check_margin()

    margin.check.assert_awaited_once_with(NOW_NS)
    degrade.enter_reduce_only_async.assert_not_awaited()
    dispatcher.notify_margin_critical.assert_not_awaited()
    dispatcher.notify_margin_warning.assert_not_awaited()


@pytest.mark.asyncio
async def test_margin_warn_without_dispatcher_does_not_degrade(clock: dict[str, int]) -> None:
    margin = SimpleNamespace(check=AsyncMock(return_value=MarginCheckResult(0.85, "warn", 85, 100)))
    monitor, _guard, degrade = _build(margin_monitor=margin)

    await monitor._check_margin()

    degrade.enter_reduce_only_async.assert_not_awaited()


@pytest.mark.asyncio
async def test_margin_critical_enters_reduce_only_and_notifies(clock: dict[str, int]) -> None:
    dispatcher = MagicMock(notify_margin_critical=AsyncMock())
    margin = SimpleNamespace(check=AsyncMock(return_value=MarginCheckResult(0.95, "critical", 95, 100)))
    monitor, _guard, degrade = _build(margin_monitor=margin, notification_dispatcher=dispatcher)

    await monitor._check_margin()

    degrade.enter_reduce_only_async.assert_awaited_once_with(reason="margin_critical_95%")
    dispatcher.notify_margin_critical.assert_awaited_once_with(ratio=0.95, used=95, available=100)


def test_data_loss_on_cooldown_does_not_retrigger_halt_but_other_reasons_still_apply(clock: dict[str, int]) -> None:
    monitor, guard, _degrade = _build(reasons=["recorder_data_loss", "rss_unhealthy"])
    monitor._cooldowns["recorder_data_loss"] = NOW_NS - 1_000_000_000

    decisions = monitor._evaluate()

    guard.trigger_halt.assert_not_called()
    assert [(d.rule_name, d.action) for d in decisions] == [("rss_unhealthy", "enter_reduce_only")]


def test_data_loss_off_cooldown_triggers_halt_exclusively(clock: dict[str, int]) -> None:
    monitor, guard, _degrade = _build(reasons=["recorder_data_loss", "rss_unhealthy"])

    decisions = monitor._evaluate()

    guard.trigger_halt.assert_called_once_with("recorder_data_loss")
    assert [(d.rule_name, d.action, d.rearm) for d in decisions] == [("recorder_data_loss", "trigger_halt", "manual")]


@pytest.mark.parametrize(
    ("reasons", "expected_rules"),
    [
        (["mystery_reason"], []),
        (["mystery_reason", "queue_depth_exceeded", "rss_unhealthy"], ["queue_depth_exceeded"]),
        (["wal_backlog_unhealthy"], ["persistence_failure"]),
        (["feed_reconnect_pending"], ["feed_gap_majority"]),
    ],
)
def test_unmapped_reasons_are_skipped_and_the_first_mapped_reason_wins(
    clock: dict[str, int], reasons: list[str], expected_rules: list[str]
) -> None:
    monitor, _guard, _degrade = _build(reasons=reasons)

    decisions = monitor._evaluate()

    assert [d.rule_name for d in decisions] == expected_rules


def test_mapped_reason_on_cooldown_is_skipped_for_the_next_mapped_reason(clock: dict[str, int]) -> None:
    monitor, _guard, _degrade = _build(reasons=["rss_unhealthy", "queue_depth_exceeded"])
    monitor._cooldowns["rss_unhealthy"] = NOW_NS - 1_000_000_000

    decisions = monitor._evaluate()

    assert [d.rule_name for d in decisions] == ["queue_depth_exceeded"]


@pytest.mark.asyncio
async def test_halt_flatten_without_dispatcher_records_the_reaction_and_evidence(
    clock: dict[str, int], fake_logger: MagicMock
) -> None:
    flattener = SimpleNamespace(
        flatten_all=AsyncMock(
            return_value=SimpleNamespace(fully_closed=2, partially_closed=0, failed=0, failed_symbols=[])
        )
    )
    writer = SimpleNamespace(record_transition_async=AsyncMock())
    monitor, _guard, _degrade = _build(state=StormGuardState.HALT, position_flattener=flattener, evidence_writer=writer)

    decisions = monitor._evaluate()
    await monitor._execute(decisions)

    flattener.flatten_all.assert_awaited_once_with()
    assert monitor._halt_reacted is True
    assert monitor._halt_flatten_attempts == 1
    assert monitor._halt_reacted_ns == NOW_NS
    assert monitor._halt_next_retry_ns == 0
    writer.record_transition_async.assert_awaited_once_with(
        scope="platform", mode="flatten_all", reason="stormguard_halt", manual_rearm_required=True
    )
    assert monitor._evaluate() == []


@pytest.mark.asyncio
async def test_halt_flatten_notifies_the_operator_of_the_result(clock: dict[str, int], fake_logger: MagicMock) -> None:
    flattener = SimpleNamespace(
        flatten_all=AsyncMock(
            return_value=SimpleNamespace(fully_closed=1, partially_closed=1, failed=1, failed_symbols=["TXFL6"])
        )
    )
    dispatcher = MagicMock(notify_flatten_result=AsyncMock())
    monitor, _guard, _degrade = _build(
        state=StormGuardState.HALT, position_flattener=flattener, notification_dispatcher=dispatcher
    )

    await monitor._execute(monitor._evaluate())

    dispatcher.notify_flatten_result.assert_awaited_once_with(
        scope="all", fully_closed=1, partially_closed=1, failed=1, failed_symbols=["TXFL6"]
    )


@pytest.mark.asyncio
async def test_heartbeat_without_position_store_reports_zero_pnl(clock: dict[str, int]) -> None:
    dispatcher = MagicMock(notify_heartbeat=AsyncMock())
    monitor, _guard, _degrade = _build(notification_dispatcher=dispatcher)

    await monitor._maybe_heartbeat()

    dispatcher.notify_heartbeat.assert_awaited_once_with(
        autonomy_state="NORMAL", pnl_scaled=0, strategies_active=0, feed_status="ok"
    )


@pytest.mark.asyncio
async def test_heartbeat_reports_position_store_pnl_and_disconnected_feed(clock: dict[str, int]) -> None:
    dispatcher = MagicMock(notify_heartbeat=AsyncMock())
    monitor, guard, _degrade = _build(notification_dispatcher=dispatcher)
    guard.position_store = SimpleNamespace(total_pnl=-123_000)
    monitor._broker_was_connected = False

    await monitor._maybe_heartbeat()

    dispatcher.notify_heartbeat.assert_awaited_once_with(
        autonomy_state="NORMAL", pnl_scaled=-123_000, strategies_active=0, feed_status="disconnected"
    )


@pytest.mark.asyncio
async def test_heartbeat_is_rate_limited_by_interval(clock: dict[str, int]) -> None:
    dispatcher = MagicMock(notify_heartbeat=AsyncMock())
    monitor, _guard, _degrade = _build(notification_dispatcher=dispatcher, heartbeat_interval_s=60.0)

    await monitor._maybe_heartbeat()
    clock["now"] += 59 * 1_000_000_000
    await monitor._maybe_heartbeat()
    clock["now"] += 1_000_000_000
    await monitor._maybe_heartbeat()

    assert dispatcher.notify_heartbeat.await_count == 2


@pytest.mark.asyncio
async def test_heartbeat_failure_is_swallowed(clock: dict[str, int], fake_logger: MagicMock) -> None:
    dispatcher = MagicMock(notify_heartbeat=AsyncMock(side_effect=RuntimeError("telegram down")))
    monitor, _guard, _degrade = _build(notification_dispatcher=dispatcher)

    await monitor._maybe_heartbeat()

    fake_logger.debug.assert_called_once_with("heartbeat_notification_failed", error="telegram down")
