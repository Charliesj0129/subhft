"""Coverage tests for hft_platform.ops.position_stuck_monitor: lifecycle, alert dedup, estimate fallbacks."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from hft_platform.ops import position_stuck_monitor as psm
from hft_platform.ops.position_stuck_monitor import PositionStuckMonitor

SEC = 1_000_000_000


class _Clock:
    def __init__(self, now_ns: int) -> None:
        self.now_ns = now_ns

    def time_ns(self) -> int:
        return self.now_ns


def _pos(
    qty: int = 1,
    *,
    strategy_id: str = "S1",
    symbol: str = "TMFL6",
    last_update_ts: int = 0,
    avg_price_scaled: int = 0,
) -> SimpleNamespace:
    return SimpleNamespace(
        net_qty=qty,
        strategy_id=strategy_id,
        symbol=symbol,
        last_update_ts=last_update_ts,
        avg_price_scaled=avg_price_scaled,
    )


class _Harness:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> None:
        self.metrics = SimpleNamespace(position_age_seconds=MagicMock(), position_stuck_alerts_total=MagicMock())
        monkeypatch.setattr(psm.MetricsRegistry, "get", staticmethod(lambda: self.metrics))
        self.clock = _Clock(1_000_000 * SEC)
        monkeypatch.setattr(psm, "time", self.clock)
        self.logger = MagicMock()
        monkeypatch.setattr(psm, "logger", self.logger)
        self.positions: dict[str, Any] = {}
        self.store = SimpleNamespace(positions=self.positions)
        kwargs.setdefault("interval_s", 5.0)
        kwargs.setdefault("alert_threshold_s", 300.0)
        self.monitor = PositionStuckMonitor(position_store=self.store, **kwargs)


@pytest.fixture
def make(monkeypatch: pytest.MonkeyPatch) -> Any:
    return lambda **kwargs: _Harness(monkeypatch, **kwargs)


async def _become_stuck(h: _Harness, **pos_kwargs: Any) -> None:
    """Observe a fresh position once, then let 400 s pass so the next tick sees it stuck."""
    h.positions["a"] = _pos(last_update_ts=h.clock.now_ns, **pos_kwargs)
    await h.monitor._tick()
    h.clock.now_ns += 400 * SEC


def _gauge_calls(h: _Harness) -> list[Any]:
    return h.metrics.position_age_seconds.labels.call_args_list


@pytest.mark.asyncio
async def test_position_without_strategy_or_symbol_is_ignored(make: Any) -> None:
    h = make()
    h.positions.update({"a": _pos(strategy_id=""), "b": _pos(symbol=""), "c": _pos(strategy_id=None)})

    await h.monitor._tick()

    assert _gauge_calls(h) == []
    assert h.monitor._seen_keys == set()


@pytest.mark.asyncio
async def test_flat_position_is_ignored(make: Any) -> None:
    h = make()
    h.positions["a"] = _pos(qty=0, last_update_ts=h.clock.now_ns - 10_000 * SEC)

    await h.monitor._tick()

    assert _gauge_calls(h) == []
    assert h.monitor._alerted_keys == set()


@pytest.mark.asyncio
async def test_recovered_position_without_a_fill_is_silent_until_it_persists_for_the_threshold(make: Any) -> None:
    dispatcher = MagicMock(notify_position_stuck=AsyncMock())
    h = make(dispatcher=dispatcher)
    h.positions["a"] = _pos(last_update_ts=0)

    await h.monitor._tick()
    h.clock.now_ns += 299 * SEC
    await h.monitor._tick()

    assert _gauge_calls(h) == []
    dispatcher.notify_position_stuck.assert_not_awaited()
    assert ("S1", "TMFL6") in h.monitor._seen_keys

    h.clock.now_ns += 1 * SEC
    await h.monitor._tick()

    h.metrics.position_age_seconds.labels.assert_called_once_with(strategy="S1", symbol="TMFL6")
    h.metrics.position_age_seconds.labels.return_value.set.assert_called_once_with(300.0)
    dispatcher.notify_position_stuck.assert_awaited_once_with(
        strategy_id="S1", symbol="TMFL6", net_qty=1, age_s=300, unrealized_ntd=None
    )


@pytest.mark.asyncio
async def test_gauge_failure_does_not_stop_the_alert(make: Any) -> None:
    dispatcher = MagicMock(notify_position_stuck=AsyncMock())
    h = make(dispatcher=dispatcher)
    h.metrics.position_age_seconds.labels.side_effect = RuntimeError("registry broken")
    await _become_stuck(h)

    await h.monitor._tick()

    dispatcher.notify_position_stuck.assert_awaited_once()
    assert ("S1", "TMFL6") in h.monitor._alerted_keys


@pytest.mark.asyncio
async def test_alert_is_deduplicated_and_rearmed_after_the_position_goes_flat(make: Any) -> None:
    dispatcher = MagicMock(notify_position_stuck=AsyncMock())
    h = make(dispatcher=dispatcher)
    await _become_stuck(h)

    await h.monitor._tick()
    await h.monitor._tick()
    assert dispatcher.notify_position_stuck.await_count == 1

    h.positions.clear()
    await h.monitor._tick()
    h.metrics.position_age_seconds.remove.assert_called_once_with("S1", "TMFL6")
    assert h.monitor._alerted_keys == set()
    assert h.monitor._seen_keys == set()
    assert h.monitor._first_observed_ns == {}

    await _become_stuck(h)
    await h.monitor._tick()
    assert dispatcher.notify_position_stuck.await_count == 2


@pytest.mark.asyncio
async def test_gauge_removal_failure_still_clears_the_tracking_state(make: Any) -> None:
    h = make()
    h.metrics.position_age_seconds.remove.side_effect = KeyError("never set")
    await _become_stuck(h)
    await h.monitor._tick()
    assert h.monitor._alerted_keys

    h.positions.clear()
    await h.monitor._tick()

    assert h.monitor._alerted_keys == set()
    assert h.monitor._seen_keys == set()
    assert h.monitor._first_observed_ns == {}


@pytest.mark.asyncio
async def test_alert_without_dispatcher_logs_and_counts_but_does_not_notify(make: Any) -> None:
    h = make()
    await _become_stuck(h, qty=-2)

    await h.monitor._tick()

    h.metrics.position_stuck_alerts_total.labels.assert_called_once_with(strategy="S1", symbol="TMFL6")
    h.metrics.position_stuck_alerts_total.labels.return_value.inc.assert_called_once_with()
    assert h.logger.warning.call_args.args == ("position_stuck_alert",)
    assert h.logger.warning.call_args.kwargs["net_qty"] == -2
    assert h.logger.warning.call_args.kwargs["age_s"] == 400


@pytest.mark.asyncio
async def test_alert_counter_failure_does_not_block_notification(make: Any) -> None:
    dispatcher = MagicMock(notify_position_stuck=AsyncMock())
    h = make(dispatcher=dispatcher)
    h.metrics.position_stuck_alerts_total.labels.side_effect = RuntimeError("counter broke")
    await _become_stuck(h)

    await h.monitor._tick()

    dispatcher.notify_position_stuck.assert_awaited_once()


@pytest.mark.asyncio
async def test_notification_failure_is_logged_and_does_not_raise(make: Any) -> None:
    dispatcher = MagicMock(notify_position_stuck=AsyncMock(side_effect=RuntimeError("telegram down")))
    h = make(dispatcher=dispatcher)
    await _become_stuck(h)

    await h.monitor._tick()

    h.logger.error.assert_called_once_with("position_stuck_notify_failed", error="telegram down")


@pytest.mark.asyncio
async def test_alert_reports_estimated_unrealized_pnl_in_ntd(make: Any) -> None:
    dispatcher = MagicMock(notify_position_stuck=AsyncMock())
    h = make(dispatcher=dispatcher, mid_price_fn=lambda symbol: 200_100_000, contract_multiplier_fn=lambda s: 10)
    await _become_stuck(h, qty=2, avg_price_scaled=200_000_000)

    await h.monitor._tick()

    dispatcher.notify_position_stuck.assert_awaited_once_with(
        strategy_id="S1", symbol="TMFL6", net_qty=2, age_s=400, unrealized_ntd=200
    )


@pytest.mark.parametrize(
    ("mid_fn", "avg", "qty"),
    [
        (None, 100, 1),
        (lambda s: 100, 0, 1),
        (lambda s: 100, 100, 0),
        (lambda s: (_ for _ in ()).throw(RuntimeError("no quote")), 100, 1),
        (lambda s: 0, 100, 1),
        (lambda s: None, 100, 1),
        (lambda s: -5, 100, 1),
    ],
)
def test_estimate_is_none_without_a_usable_mid_or_basis(make: Any, mid_fn: Any, avg: int, qty: int) -> None:
    h = make(mid_price_fn=mid_fn)

    assert h.monitor._estimate_unrealized_ntd("TMFL6", qty, avg) is None


@pytest.mark.parametrize(
    ("multiplier_fn", "expected"),
    [
        (None, 100),
        (lambda s: 50, 500),
        (lambda s: 0, 100),
        (lambda s: None, 100),
        (lambda s: (_ for _ in ()).throw(RuntimeError("no multiplier")), 100),
    ],
)
def test_estimate_multiplier_falls_back_to_ten(make: Any, multiplier_fn: Any, expected: int) -> None:
    h = make(mid_price_fn=lambda s: 100_000 + 100_000, contract_multiplier_fn=multiplier_fn)

    assert h.monitor._estimate_unrealized_ntd("TMFL6", 1, 100_000) == expected


def test_estimate_of_a_short_in_profit_is_positive_and_a_long_in_loss_is_negative(make: Any) -> None:
    h = make(mid_price_fn=lambda s: 199_900_000)

    assert h.monitor._estimate_unrealized_ntd("TMFL6", -1, 200_000_000) == 100
    assert h.monitor._estimate_unrealized_ntd("TMFL6", 1, 200_000_000) == -100


def test_estimate_is_none_when_the_quantity_cannot_be_multiplied(make: Any) -> None:
    h = make(mid_price_fn=lambda s: 200_100_000)

    assert h.monitor._estimate_unrealized_ntd("TMFL6", "2", 200_000_000) is None


class _StopAfter:
    """Replaces the monitor's asyncio handle: sleep records, then stops the loop."""

    def __init__(self, monitor: PositionStuckMonitor, sleeps_allowed: int) -> None:
        self.monitor = monitor
        self.delays: list[float] = []
        self.sleeps_allowed = sleeps_allowed
        self.CancelledError = asyncio.CancelledError
        self.create_task = asyncio.create_task

    async def sleep(self, delay: float) -> None:
        self.delays.append(delay)
        if len(self.delays) >= self.sleeps_allowed:
            self.monitor._running = False


@pytest.mark.asyncio
async def test_run_ticks_every_interval_until_stopped(make: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    h = make(interval_s=7.0)
    ticks: list[int] = []

    async def fake_tick(self: PositionStuckMonitor) -> None:
        ticks.append(1)

    monkeypatch.setattr(PositionStuckMonitor, "_tick", fake_tick)
    fake_asyncio = _StopAfter(h.monitor, sleeps_allowed=2)
    monkeypatch.setattr(psm, "asyncio", fake_asyncio)

    await h.monitor.run()

    assert ticks == [1, 1]
    assert fake_asyncio.delays == [7.0, 7.0]
    h.logger.info.assert_called_once_with("position_stuck_monitor_started", interval_s=7.0, alert_threshold_s=300.0)


@pytest.mark.asyncio
async def test_loop_survives_a_failing_tick_and_keeps_polling(make: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    h = make()
    outcomes: list[Exception | None] = [RuntimeError("store unavailable"), None]

    async def flaky_tick(self: PositionStuckMonitor) -> None:
        outcome = outcomes.pop(0)
        if outcome is not None:
            raise outcome

    monkeypatch.setattr(PositionStuckMonitor, "_tick", flaky_tick)
    fake_asyncio = _StopAfter(h.monitor, sleeps_allowed=2)
    monkeypatch.setattr(psm, "asyncio", fake_asyncio)
    h.monitor._running = True

    await h.monitor._loop()

    assert outcomes == []
    h.logger.error.assert_called_once_with("position_stuck_monitor_error", error="store unavailable")


@pytest.mark.asyncio
async def test_loop_propagates_cancellation(make: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    h = make()

    async def cancelled_tick(self: PositionStuckMonitor) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(PositionStuckMonitor, "_tick", cancelled_tick)
    h.monitor._running = True

    with pytest.raises(asyncio.CancelledError):
        await h.monitor._loop()

    h.logger.error.assert_not_called()


@pytest.mark.asyncio
async def test_loop_does_not_tick_when_not_running(make: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    h = make()
    tick = AsyncMock()
    monkeypatch.setattr(PositionStuckMonitor, "_tick", tick)

    await h.monitor._loop()

    tick.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_creates_one_task_and_stop_cancels_it(make: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    h = make(interval_s=3600.0)
    ticked = asyncio.Event()

    async def signalling_tick(self: PositionStuckMonitor) -> None:
        ticked.set()

    monkeypatch.setattr(PositionStuckMonitor, "_tick", signalling_tick)

    await h.monitor.start()
    first_task = h.monitor._task
    await h.monitor.start()
    await asyncio.wait_for(ticked.wait(), timeout=5)

    assert first_task is not None
    assert h.monitor._task is first_task
    assert h.monitor._running is True
    assert h.logger.info.call_count == 1

    await h.monitor.stop()

    assert first_task.cancelled()
    assert h.monitor._task is None
    assert h.monitor._running is False


@pytest.mark.asyncio
async def test_stop_without_a_task_only_clears_the_running_flag(make: Any) -> None:
    h = make()
    h.monitor._running = True

    await h.monitor.stop()

    assert h.monitor._running is False
    assert h.monitor._task is None
