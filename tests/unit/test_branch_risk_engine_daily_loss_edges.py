"""RiskEngine daily-loss plumbing: missing validator or guard, and alert scheduling.

A HALT must stand even when its Telegram alert cannot be scheduled, and the
alert must reach a loop bound on another thread (validate() can run on a broker
or recorder thread).
"""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import MagicMock

import pytest

from hft_platform.contracts.strategy import StormGuardState
from hft_platform.risk import engine as engine_module
from hft_platform.risk.engine import RiskEngine
from hft_platform.risk.validators import DailyLossLimitValidator, PriceBandValidator

CONFIG = """
global_defaults:
  max_price_cap: 5000.0
  tick_size: 0.01
  price_band_ticks: 20
risk:
  max_order_size: 100
  max_position: 200
  max_notional: 10000000
"""


class _Dispatcher:
    def __init__(self, expected_calls: int = 2) -> None:
        self.calls: list[tuple] = []
        self.done = threading.Event()
        self._expected = expected_calls

    async def notify_daily_loss(self, total_pnl, limit):
        self.calls.append(("daily_loss", total_pnl, limit, threading.get_ident()))
        self._finish()

    async def notify_halt(self, reason):
        self.calls.append(("halt", reason, threading.get_ident()))
        self._finish()

    def _finish(self) -> None:
        if len(self.calls) >= self._expected:
            self.done.set()


def _engine(tmp_path, *, dispatcher=None) -> RiskEngine:
    cfg = tmp_path / "risk.yaml"
    cfg.write_text(CONFIG, encoding="utf-8")
    return RiskEngine(
        str(cfg),
        asyncio.Queue(),
        asyncio.Queue(),
        position_provider=lambda *_: 0,
        notification_dispatcher=dispatcher,
    )


def _daily(engine: RiskEngine) -> DailyLossLimitValidator:
    return next(v for v in engine.validators if isinstance(v, DailyLossLimitValidator))


def _latch(engine: RiskEngine, *, intraday: bool) -> DailyLossLimitValidator:
    validator = _daily(engine)
    validator.halt_triggered = True
    validator._accumulated_loss = {"s1": -120_000}
    validator._intraday_pnl_enabled = intraday
    return validator


@pytest.fixture
def loop_thread():
    loop = asyncio.new_event_loop()
    started = threading.Event()

    def serve() -> None:
        asyncio.set_event_loop(loop)
        started.set()
        loop.run_forever()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    assert started.wait(5)
    yield loop, thread
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)
    loop.close()


def test_halt_exemption_is_false_when_the_engine_has_no_storm_guard(tmp_path):
    engine = _engine(tmp_path)
    engine.storm_guard = None

    assert engine._is_halt_exempt("maker") is False


def test_halt_exemption_follows_the_guard_when_one_is_wired(tmp_path):
    engine = _engine(tmp_path)

    assert engine._is_halt_exempt("maker") is False
    engine.storm_guard.grant_halt_exemption("maker")
    assert engine._is_halt_exempt("maker") is True


def test_daily_loss_hold_sync_is_a_noop_without_a_storm_guard(tmp_path):
    engine = _engine(tmp_path)
    engine.storm_guard = None

    assert engine._sync_daily_loss_hold() is None


def test_daily_loss_hold_follows_the_validator_latch(tmp_path):
    engine = _engine(tmp_path)
    _daily(engine).halt_triggered = True

    engine._sync_daily_loss_hold()
    assert engine.storm_guard.daily_loss_hold is True

    _daily(engine).halt_triggered = False
    engine._sync_daily_loss_hold()
    assert engine.storm_guard.daily_loss_hold is False


def test_unrealized_pnl_update_still_rechecks_halt_when_no_daily_validator_is_wired(tmp_path):
    engine = _engine(tmp_path)
    engine.validators = [v for v in engine.validators if isinstance(v, PriceBandValidator)]
    checks = MagicMock()
    engine._check_daily_loss_halt = checks

    engine.update_unrealized_pnl(-5_000_000)

    assert checks.call_count == 1
    assert engine.storm_guard.state == StormGuardState.NORMAL


def test_unrealized_pnl_update_reaches_the_daily_validator_past_the_other_validators(tmp_path):
    engine = _engine(tmp_path)
    daily = _daily(engine)
    daily.update_unrealized = MagicMock()

    engine.update_unrealized_pnl(-1_234, complete=True)

    daily.update_unrealized.assert_called_once_with(-1_234, complete=True)


def test_roll_boundary_reaches_the_daily_validator_past_the_other_validators(tmp_path):
    engine = _engine(tmp_path)
    daily = _daily(engine)
    daily.roll_daily_boundary = MagicMock()
    engine._sync_daily_loss_hold = MagicMock()

    engine.roll_daily_loss_boundary()

    assert daily.roll_daily_boundary.call_count == 1
    assert engine._sync_daily_loss_hold.call_count == 1


def test_roll_boundary_still_resyncs_the_hold_when_no_daily_validator_is_wired(tmp_path):
    engine = _engine(tmp_path)
    engine.validators = [v for v in engine.validators if isinstance(v, PriceBandValidator)]
    engine._sync_daily_loss_hold = MagicMock()

    engine.roll_daily_loss_boundary()

    assert engine._sync_daily_loss_hold.call_count == 1


def test_halt_stands_and_alert_is_dropped_when_no_loop_is_available(tmp_path, monkeypatch):
    dispatcher = MagicMock()
    engine = _engine(tmp_path, dispatcher=dispatcher)
    _latch(engine, intraday=False)
    spy = MagicMock()
    monkeypatch.setattr(engine_module, "logger", spy)

    engine._check_daily_loss_halt()

    assert engine.storm_guard.state == StormGuardState.HALT
    assert dispatcher.notify_daily_loss.call_count == 0
    assert dispatcher.notify_halt.call_count == 0
    warned = [call.args[0] for call in spy.warning.call_args_list if call.args]
    assert "daily_loss_notification_skipped_no_loop" in warned


def test_halt_stands_and_alert_is_dropped_when_the_bound_loop_is_closed(tmp_path):
    dispatcher = MagicMock()
    engine = _engine(tmp_path, dispatcher=dispatcher)
    _latch(engine, intraday=False)
    closed = asyncio.new_event_loop()
    closed.close()
    engine.storm_guard.bind_loop(closed)

    engine._check_daily_loss_halt()

    assert engine.storm_guard.state == StormGuardState.HALT
    assert dispatcher.notify_halt.call_count == 0


def test_cross_thread_halt_schedules_both_alerts_on_the_bound_loop_with_the_fallback_limit(tmp_path, loop_thread):
    loop, thread = loop_thread
    dispatcher = _Dispatcher()
    engine = _engine(tmp_path, dispatcher=dispatcher)
    validator = _latch(engine, intraday=False)
    engine.storm_guard.bind_loop(loop)

    engine._check_daily_loss_halt()

    assert dispatcher.done.wait(5)
    by_kind = {call[0]: call for call in dispatcher.calls}
    assert engine.storm_guard.state == StormGuardState.HALT
    assert by_kind["daily_loss"][1] == -120_000 + validator.daily_unrealized()
    assert by_kind["daily_loss"][2] == validator._default_max_daily_loss
    assert by_kind["halt"][1] == "DAILY_LOSS_LIMIT_EXCEEDED"
    assert {call[-1] for call in dispatcher.calls} == {thread.ident}
    assert thread.ident != threading.get_ident()


def test_cross_thread_halt_reports_the_hard_limit_when_intraday_pnl_is_enabled(tmp_path, loop_thread):
    loop, _ = loop_thread
    dispatcher = _Dispatcher()
    engine = _engine(tmp_path, dispatcher=dispatcher)
    validator = _latch(engine, intraday=True)
    engine.storm_guard.bind_loop(loop)

    engine._check_daily_loss_halt()

    assert dispatcher.done.wait(5)
    reported_limit = next(call[2] for call in dispatcher.calls if call[0] == "daily_loss")
    assert reported_limit == validator._hard_limit_threshold_scaled


def test_a_second_halt_check_while_already_halted_sends_no_second_alert(tmp_path, loop_thread):
    loop, _ = loop_thread
    dispatcher = _Dispatcher()
    engine = _engine(tmp_path, dispatcher=dispatcher)
    _latch(engine, intraday=False)
    engine.storm_guard.bind_loop(loop)
    engine._check_daily_loss_halt()
    assert dispatcher.done.wait(5)

    engine._check_daily_loss_halt()
    asyncio.run_coroutine_threadsafe(asyncio.sleep(0), loop).result(5)

    assert len(dispatcher.calls) == 2
