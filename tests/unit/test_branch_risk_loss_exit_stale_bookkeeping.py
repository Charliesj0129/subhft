"""LossExitController forgets retry state for positions that no longer need an exit.

``_last_submit_ns`` and ``_unpriced_logged_ns`` throttle retries and log noise.
Stale entries would delay the next legitimate exit or hide its first log line,
so a symbol or order that drops out of the plan starts fresh.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from hft_platform.contracts.strategy import IntentType
from hft_platform.risk import loss_exit as loss_exit_module
from hft_platform.risk.loss_exit import LossExitController, OpenPosition

SCALE = 10_000
TICK = SCALE
NS = 1_000_000_000
T0 = 1_700_000_000 * NS


def _plan(ctrl: LossExitController, positions, *, now: int, daily_halt: bool, book):
    return ctrl.plan(
        now_ns=now,
        positions=positions,
        daily_halt=daily_halt,
        position_loss_limit_scaled=0,
        expiry_enabled=False,
        l1=lambda _s: book,
        multiplier=lambda _s: 10,
        tick_size=lambda _s: TICK,
    )


def _long() -> OpenPosition:
    return OpenPosition("R47_MAKER_TMF", "TMFK6", 1, 46_700 * SCALE)


@pytest.fixture
def spy_logger(monkeypatch):
    spy = MagicMock()
    monkeypatch.setattr(loss_exit_module, "logger", spy)
    return spy


def _unpriced_warnings(spy) -> int:
    return sum(1 for call in spy.warning.call_args_list if call.args and call.args[0] == "loss_exit_unpriced")


def test_unpriced_log_is_throttled_while_the_trigger_persists(spy_logger):
    ctrl = LossExitController()

    for second in range(3):
        assert _plan(ctrl, [_long()], now=T0 + second * NS, daily_halt=True, book=None) == []

    assert _unpriced_warnings(spy_logger) == 1
    assert set(ctrl._unpriced_logged_ns) == {"TMFK6"}


def test_unpriced_log_restarts_after_the_trigger_clears(spy_logger):
    ctrl = LossExitController()

    _plan(ctrl, [_long()], now=T0, daily_halt=True, book=None)
    _plan(ctrl, [_long()], now=T0 + NS, daily_halt=False, book=None)
    assert ctrl._unpriced_logged_ns == {}
    _plan(ctrl, [_long()], now=T0 + 2 * NS, daily_halt=True, book=None)

    assert _unpriced_warnings(spy_logger) == 2


def test_unpriced_state_is_dropped_once_the_position_is_flat(spy_logger):
    ctrl = LossExitController()

    _plan(ctrl, [_long()], now=T0, daily_halt=True, book=None)
    _plan(ctrl, [], now=T0 + NS, daily_halt=True, book=None)

    assert ctrl._unpriced_logged_ns == {}
    assert ctrl._last_submit_ns == {}


def test_cancel_retry_is_throttled_then_fresh_after_the_order_disappears():
    ctrl = LossExitController(retry_interval_s=10.0)
    orders = [("R47:123", "R47", "TMFK6")]

    first = ctrl.cancel_intents(orders, T0)
    throttled = ctrl.cancel_intents(orders, T0 + NS)
    assert ctrl.cancel_intents([], T0 + 2 * NS) == []
    assert ctrl._last_submit_ns == {}
    again = ctrl.cancel_intents(orders, T0 + 3 * NS)

    assert [i.target_order_id for i in first] == ["R47:123"]
    assert first[0].intent_type == IntentType.CANCEL
    assert throttled == []
    assert [i.target_order_id for i in again] == ["R47:123"]


def test_cancel_cleanup_keeps_unrelated_exit_retry_state():
    ctrl = LossExitController(retry_interval_s=10.0)
    ctrl._last_submit_ns["TMFK6"] = T0
    ctrl.cancel_intents([("R47:5", "R47", "TMFK6")], T0)

    ctrl.cancel_intents([], T0 + NS)

    assert ctrl._last_submit_ns == {"TMFK6": T0}


def test_cancel_cleanup_only_drops_orders_that_are_no_longer_listed():
    ctrl = LossExitController(retry_interval_s=10.0)
    ctrl.cancel_intents([("R47:1", "R47", "TMFK6"), ("R47:2", "R47", "TMFK6")], T0)

    ctrl.cancel_intents([("R47:2", "R47", "TMFK6")], T0 + NS)

    assert set(ctrl._last_submit_ns) == {"cancel:R47:2"}
