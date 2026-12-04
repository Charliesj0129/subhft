"""StormGuard: threshold reload clamp, halt-callback hygiene, reduce-only side check, exemptions."""

from __future__ import annotations

import os
from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.risk import storm_guard as storm_guard_module
from hft_platform.risk.storm_guard import RiskThresholds, StormGuard, StormGuardState


@pytest.fixture(autouse=True)
def _clean_stormguard_env(monkeypatch):
    for name in list(os.environ):
        if name.startswith("HFT_STORMGUARD_"):
            monkeypatch.delenv(name, raising=False)


@pytest.fixture
def spy_logger(monkeypatch):
    spy = MagicMock()
    monkeypatch.setattr(storm_guard_module, "logger", spy)
    return spy


def _guard(**kwargs) -> StormGuard:
    return StormGuard(thresholds=RiskThresholds(), **kwargs)


def _logged(spy, level: str) -> list[str]:
    return [call.args[0] for call in getattr(spy, level).call_args_list if call.args]


@pytest.mark.parametrize(("configured", "expected"), [(0, 1), (-4, 1), (1, 1), (4, 4), ("7", 7)])
def test_reload_thresholds_clamps_the_order_rtt_storm_count_to_at_least_one(configured, expected):
    guard = _guard()

    guard.reload_thresholds({"risk": {"order_rtt_storm_count": configured}})

    assert guard.thresholds.order_rtt_storm_count == expected
    assert guard._order_rtt_slow_ts.maxlen == expected


def test_reload_thresholds_applies_nothing_when_one_key_is_unparseable():
    guard = _guard()
    before = (guard.thresholds.order_rtt_storm_count, guard.thresholds.latency_storm_us)

    with pytest.raises(ValueError):
        guard.reload_thresholds({"risk": {"order_rtt_storm_count": 9, "latency_storm_us": "not-a-number"}})

    assert (guard.thresholds.order_rtt_storm_count, guard.thresholds.latency_storm_us) == before


def test_reload_thresholds_keeps_the_slow_order_window_contents_when_it_resizes():
    guard = StormGuard(thresholds=RiskThresholds(order_rtt_storm_us=100_000, order_rtt_storm_count=3))
    guard.observe_order_rtt_us(200_000)
    guard.observe_order_rtt_us(210_000)
    held = list(guard._order_rtt_slow_ts)
    assert len(held) == 2

    guard.reload_thresholds({"risk": {"order_rtt_storm_count": 6}})
    assert guard._order_rtt_slow_ts.maxlen == 6
    assert list(guard._order_rtt_slow_ts) == held

    guard.reload_thresholds({"risk": {"order_rtt_storm_count": 1}})
    assert guard._order_rtt_slow_ts.maxlen == 1
    assert list(guard._order_rtt_slow_ts) == held[-1:]


def test_fire_halt_callback_without_a_callback_returns_quietly(spy_logger):
    guard = _guard()

    assert guard._fire_halt_callback() is None
    assert _logged(spy_logger, "error") == []
    assert _logged(spy_logger, "warning") == []


def test_halt_is_entered_even_when_no_halt_callback_is_wired():
    guard = _guard()

    guard.trigger_halt("KILL_SWITCH_FILE")

    assert guard.state == StormGuardState.HALT


def test_halt_callback_that_raises_does_not_undo_the_halt(spy_logger):
    def boom() -> None:
        raise RuntimeError("telegram down")

    guard = _guard(on_halt_callback=boom)

    guard.trigger_halt("DAILY_LOSS_LIMIT_EXCEEDED")

    assert guard.state == StormGuardState.HALT
    assert "on_halt_callback_error" in _logged(spy_logger, "error")


def test_halt_callback_done_ignores_a_cancelled_future(spy_logger):
    future: Future = Future()
    assert future.cancel() is True

    StormGuard._halt_callback_done(future)

    assert _logged(spy_logger, "error") == []


def test_halt_callback_done_logs_a_failed_future(spy_logger):
    future: Future = Future()
    future.set_exception(RuntimeError("notify failed"))

    StormGuard._halt_callback_done(future)

    assert _logged(spy_logger, "error") == ["halt_callback_failed"]


def test_halt_callback_done_is_silent_for_a_successful_future(spy_logger):
    future: Future = Future()
    future.set_result(None)

    StormGuard._halt_callback_done(future)

    assert _logged(spy_logger, "error") == []


def _intent(*, side, qty=1, intent_type=IntentType.NEW, strategy_id="s1") -> SimpleNamespace:
    return SimpleNamespace(
        intent_type=intent_type, side=side, qty=qty, symbol="TMFK6", strategy_id=strategy_id, price=1, tif=TIF.IOC
    )


@pytest.mark.parametrize("bad_side", [0, 3, 99, -1, None])
def test_an_unknown_side_never_counts_as_reducing_a_long(bad_side):
    guard = _guard(position_provider=lambda symbol, strategy_id: 5)

    assert guard._intent_reduces_position(_intent(side=bad_side)) is False


def test_a_real_sell_counts_as_reducing_a_long_but_a_buy_does_not():
    guard = _guard(position_provider=lambda symbol, strategy_id: 5)

    assert guard._intent_reduces_position(_intent(side=Side.SELL)) is True
    assert guard._intent_reduces_position(_intent(side=Side.BUY)) is False


def test_halt_blocks_an_order_with_an_unknown_side_instead_of_passing_it_as_a_cover():
    guard = _guard(position_provider=lambda symbol, strategy_id: 5)
    guard.trigger_halt("DAILY_LOSS_LIMIT_EXCEEDED")

    blocked = guard.validate(_intent(side=99))
    covered = guard.validate(_intent(side=Side.SELL))

    assert blocked == (False, "STORMGUARD_HALT")
    assert covered == (True, "HALT_REDUCE_ONLY")


def test_report_norm_recovery_is_a_noop_when_no_failure_is_active(spy_logger):
    guard = _guard()

    guard.report_norm_recovery()

    assert guard._norm_failure_active is False
    assert "normalizer_recovered_flag_cleared" not in _logged(spy_logger, "info")


def test_report_norm_recovery_holds_the_flag_until_the_anti_flap_period_passes(monkeypatch, spy_logger):
    guard = _guard()
    monkeypatch.setattr(StormGuard, "_FEATURE_RECOVERY_HOLD_S", 5.0)
    guard.report_norm_failure(3)
    assert guard._norm_failure_active is True

    guard.report_norm_recovery()
    assert guard._norm_failure_active is True

    guard._norm_failure_storm_ts -= 6.0
    guard.report_norm_recovery()
    assert guard._norm_failure_active is False
    assert "normalizer_recovered_flag_cleared" in _logged(spy_logger, "info")


def test_grant_halt_exemption_refuses_a_new_strategy_at_the_cardinality_cap(spy_logger):
    guard = _guard()
    cap = StormGuard._MAX_HALT_EXEMPT_STRATEGIES

    granted = [guard.grant_halt_exemption(f"s{i}") for i in range(cap)]
    over = guard.grant_halt_exemption("one_too_many")

    assert all(granted)
    assert over is False
    assert guard.is_halt_exempt("one_too_many") is False
    assert len(guard._halt_exempt_strategies) == cap
    assert "halt_exempt_grant_rejected_cardinality" in _logged(spy_logger, "warning")


def test_grant_halt_exemption_succeeds_again_once_a_slot_is_revoked():
    guard = _guard()
    cap = StormGuard._MAX_HALT_EXEMPT_STRATEGIES
    for i in range(cap):
        guard.grant_halt_exemption(f"s{i}")

    assert guard.revoke_halt_exemption("s0") is True

    assert guard.grant_halt_exemption("replacement") is True
    assert guard.is_halt_exempt("replacement") is True
    assert guard.is_halt_exempt("s0") is False


def test_a_halt_exempt_strategy_passes_halt_but_an_order_from_another_is_blocked():
    guard = _guard()
    guard.grant_halt_exemption("maker")
    guard.trigger_halt("DAILY_LOSS_LIMIT_EXCEEDED")
    order = OrderIntent(
        intent_id=1, strategy_id="maker", symbol="TMFK6", intent_type=IntentType.NEW, side=Side.BUY, price=1, qty=1
    )

    assert guard.validate(order) == (True, "HALT_EXEMPT")
    assert guard.validate(_intent(side=Side.BUY, strategy_id="other")) == (False, "STORMGUARD_HALT")
