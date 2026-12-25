"""StormGuard: thresholds of one unit, exact cooldown edges, holds, and who is told of a change."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side, StormGuardState
from hft_platform.risk import storm_guard as storm_guard_module
from hft_platform.risk.storm_guard import RiskThresholds, StormGuard

NORMAL, WARM, STORM, HALT = (
    StormGuardState.NORMAL,
    StormGuardState.WARM,
    StormGuardState.STORM,
    StormGuardState.HALT,
)
HOLDS = ("reconciliation", "daily_loss", "kill_switch", "manual_latch")


@pytest.fixture
def clock(monkeypatch):
    now = {"s": 1_000.0}
    monkeypatch.setattr(storm_guard_module.time, "monotonic", lambda: now["s"])
    return now


def _guard(**thresholds) -> StormGuard:
    guard = StormGuard(RiskThresholds())
    guard.reload_thresholds({"risk": {"order_rtt_storm_count": 1}})
    for name, value in thresholds.items():
        setattr(guard.thresholds, name, value)
    return guard


def _order(side: Side = Side.SELL, qty: int = 1) -> OrderIntent:
    return OrderIntent(1, "S", "TMFR1", IntentType.NEW, side, 100, qty)


@pytest.mark.parametrize(("warm", "storm", "armed"), [(1, 0, True), (0, 1, True), (0, 0, False)])
def test_either_order_rtt_threshold_arms_the_input(warm, storm, armed) -> None:
    assert _guard(order_rtt_warm_us=warm, order_rtt_storm_us=storm)._order_rtt_armed() is armed


def test_thresholds_of_one_microsecond_are_armed(clock) -> None:
    guard = _guard(order_rtt_storm_us=1, order_rtt_warm_us=1)
    guard.observe_order_rtt_us(1)
    assert guard._drain_order_rtt_peak_us() == 1
    assert guard._order_rtt_storm_active() is True
    quiet = _guard(order_rtt_storm_us=0, order_rtt_warm_us=1)
    assert quiet.update(order_rtt_us=1) == WARM
    explicit = _guard(order_rtt_storm_us=1, order_rtt_warm_us=0)
    assert explicit.update(order_rtt_us=1) == STORM
    silent = _guard(broker_stall_storm_us=1)
    silent.set_broker_stall_provider(lambda: 1_000)
    assert silent.update() == STORM


def test_a_disarmed_order_rtt_storm_neither_counts_nor_holds(clock) -> None:
    guard = _guard(order_rtt_storm_us=0)
    guard.observe_order_rtt_us(5)
    assert not guard._order_rtt_slow_ts
    guard.thresholds.order_rtt_storm_us = 1
    guard.observe_order_rtt_us(5)
    assert guard._order_rtt_storm_active() is True
    guard.thresholds.order_rtt_storm_us = 0
    assert guard._order_rtt_storm_active() is False
    assert guard._order_rtt_storm_on is False


def test_the_slow_order_window_and_dwell_include_their_last_instant(clock) -> None:
    guard = _guard()
    guard.reload_thresholds({"risk": {"order_rtt_storm_count": 2}})
    guard.thresholds.order_rtt_storm_us = 10
    guard.thresholds.order_rtt_storm_window_s = 4.0
    guard.thresholds.order_rtt_storm_dwell_s = 8.0
    guard.observe_order_rtt_us(10)
    clock["s"] += 4.0
    guard.observe_order_rtt_us(10)
    assert guard._order_rtt_storm_active() is True
    clock["s"] += 7.5
    assert guard._order_rtt_storm_active() is True
    clock["s"] += 0.5
    assert guard._order_rtt_storm_active() is False


@pytest.mark.parametrize(
    ("stamp", "tick"),
    [
        ("_feed_gap_deescalation_ts", {"feed_gap_s": 1e9}),
        ("_latency_deescalation_ts", {"latency_us": 10**9}),
    ],
)
@pytest.mark.parametrize(
    ("ended", "now", "state"), [(0.0, 1.0, STORM), (0.5, 1.0, NORMAL), (0.5, 10.5, STORM), (0.5, 10.25, NORMAL)]
)
def test_reescalation_is_suppressed_only_inside_the_cooldown(clock, stamp, tick, ended, now, state) -> None:
    guard = _guard()
    guard._feed_gap_reescalation_cooldown_s = guard._latency_reescalation_cooldown_s = 10.0
    setattr(guard, stamp, ended)
    clock["s"] = now
    assert guard.update(**tick) == state


@pytest.mark.parametrize("hold", [*HOLDS, "boot_recovery"])
def test_a_held_halt_is_reported_and_restarts_the_clear_count(clock, hold) -> None:
    guard = _guard()
    guard.trigger_halt("test")
    setattr(guard, f"_{hold}_hold", True)
    guard._de_escalate_count = 3
    clock["s"] += 1_000.0
    assert guard.update() == HALT
    assert guard._de_escalate_count == 0


@pytest.mark.parametrize(("entered", "cooldown"), [(STORM, "_storm_cooldown_s"), (WARM, "_warm_cooldown_s")])
def test_a_cooldown_is_over_at_its_last_instant(clock, entered, cooldown) -> None:
    guard = _guard()
    guard._de_escalate_threshold = 1
    setattr(guard, cooldown, 8.0)
    latency = guard.thresholds.latency_warm_us if entered == WARM else guard.thresholds.latency_storm_us
    assert guard.update(latency_us=latency) == entered
    clock["s"] += 7.5
    assert guard.update() == entered
    clock["s"] += 0.5
    assert guard.update() == NORMAL
    assert guard._de_escalate_count == 0
    assert guard._warm_deescalation_ts == (clock["s"] if entered == WARM else 0.0)


def test_a_released_halt_ends_at_the_last_instant_of_its_cooldown(clock) -> None:
    guard = _guard()
    guard._de_escalate_threshold = 1
    guard._halt_cooldown_s = 8.0
    guard.trigger_halt("test")
    clock["s"] += 7.5
    assert guard.update() == HALT
    clock["s"] += 0.5
    assert guard.update() == NORMAL


def test_only_an_entry_into_halt_calls_the_halt_callback(clock) -> None:
    calls = MagicMock()
    guard = StormGuard(RiskThresholds(), on_halt_callback=calls)
    guard.update()
    guard.update(latency_us=10**9)
    calls.assert_not_called()
    guard.trigger_halt("test")
    calls.assert_called_once()


def test_every_state_sink_hears_each_transition_in_order(clock) -> None:
    guard = _guard()
    mirrored, subscribed = [], []
    guard.set_state_sink(mirrored.append)
    guard.add_state_sink(subscribed.append)
    guard.trigger_storm("test")
    guard.trigger_halt("test")
    assert mirrored == subscribed == [int(NORMAL), int(STORM), int(HALT)]
    assert guard._transition_seq == 2


def test_leaving_an_invalid_state_is_recorded_as_minus_one(clock) -> None:
    guard = _guard()
    guard.state = "broken"
    guard._transition(HALT, "test")
    assert guard._pending_transition_emit[-1]["old_state_int"] == -1


ESCALATIONS = {
    "storm": lambda guard: guard.trigger_storm("test"),
    "feature": lambda guard: guard.report_feature_failure(3),
    "normalizer": lambda guard: guard.report_norm_failure(3),
    "crossed_book": lambda guard: guard.update_with_lob(200, -1),
    "halt": lambda guard: guard.trigger_halt("test"),
}


@pytest.mark.parametrize("cause", ESCALATIONS)
def test_an_escalation_restarts_the_clear_count_and_is_published(clock, cause) -> None:
    guard = _guard()
    guard._de_escalate_count = 3
    ESCALATIONS[cause](guard)
    assert guard.state == (HALT if cause == "halt" else STORM)
    assert guard._de_escalate_count == 0
    assert guard._pending_transition_emit == []


@pytest.mark.parametrize("cause", ["feature", "normalizer"])
def test_a_component_failure_inside_a_storm_is_no_new_storm(clock, cause) -> None:
    guard = _guard()
    guard.trigger_storm("first")
    clock["s"] += 5.0
    ESCALATIONS[cause](guard)
    assert guard._transition_seq == 1
    assert guard._storm_entry_ts == 1_000.0


@pytest.mark.parametrize("domain", ["feature", "norm"])
def test_a_component_recovery_counts_from_the_end_of_its_hold(clock, domain) -> None:
    guard = _guard()
    getattr(guard, f"report_{domain}_failure")(3)
    clock["s"] += guard._FEATURE_RECOVERY_HOLD_S - 0.5
    getattr(guard, f"report_{domain}_recovery")()
    assert getattr(guard, f"_{domain}_failure_active") is True
    clock["s"] += 0.5
    getattr(guard, f"report_{domain}_recovery")()
    assert getattr(guard, f"_{domain}_failure_active") is False


def test_an_unwired_or_broken_silence_probe_reads_zero() -> None:
    guard = _guard()
    assert guard.broker_silence_ns() == 0
    guard.set_broker_stall_provider(lambda: 1 // 0)
    assert guard.broker_silence_ns() == 0


def test_a_backpressure_threshold_of_one_microsecond_holds_orders() -> None:
    guard = _guard(broker_backpressure_silence_us=1)
    guard.set_broker_stall_provider(lambda: 1_000)
    assert guard.backpressure_blocks(_order()) is True


def _unavailable(*_):
    raise RuntimeError("no position")


@pytest.mark.parametrize("provider", [_unavailable, lambda *_: None, lambda *_: 0])
def test_an_unknown_or_flat_position_is_not_reduced(provider) -> None:
    guard = _guard()
    guard.set_position_provider(provider)
    assert guard._intent_reduces_position(_order(Side.SELL)) is False


def _broken(_strategy: str) -> None:
    raise RuntimeError("sink down")


def test_a_revoked_exemption_reaches_every_reader() -> None:
    guard = StormGuard(RiskThresholds(), halt_exempt_strategies=frozenset({"S"}))
    heard = SimpleNamespace(sink=[], subscriber=[], sink_failed=[], subscriber_failed=[])
    guard.add_halt_exempt_sink(heard.subscriber.append)
    guard.add_halt_exempt_sink(_broken)
    guard.add_halt_exempt_sink(_broken, heard.subscriber_failed.append)
    guard.set_halt_exempt_sink(heard.sink.append)
    assert guard.revoke_halt_exemption("S") is True
    guard.grant_halt_exemption("T")
    guard.set_halt_exempt_sink(_broken, heard.sink_failed.append)
    assert guard.revoke_halt_exemption("T") is True
    assert heard.sink == ["S"]
    assert heard.sink_failed == ["T"]
    assert heard.subscriber == heard.subscriber_failed == ["S", "T"]
    assert guard._halt_exempt_strategies == frozenset()
