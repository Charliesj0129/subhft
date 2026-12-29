"""2026-08-21: a latched daily-loss stop flapped HALT to NORMAL and back, and the flapping spent the restart budget.

Feeds the real DailyLossLimitValidator the 670 NTD realized loss recorded for the 2026-08-21 hard-limit halt, then
drives the real RiskEngine._check_daily_loss_halt and StormGuard.update through twelve 65-second cycles of clean
market ticks. Each HALT-to-NORMAL de-escalation is followed by a controlled restart of the order service through the
real HFTSystem._try_restart_service, called the way the supervisor's clean-exit branch calls it.
"""

from __future__ import annotations

import inspect
import sys
from pathlib import Path
from unittest import mock

import _rig

SRC = _rig.pin_tree()

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side
from hft_platform.risk.engine import RiskEngine
from hft_platform.risk.storm_guard import StormGuard, StormGuardState
from hft_platform.risk.validators import DailyLossLimitValidator
from hft_platform.services.system import HFTSystem

PRICE_SCALE = 10_000


class Clock:
    def __init__(self, start_s: float) -> None:
        self.now_s = start_s

    def monotonic(self) -> float:
        return self.now_s


class SpyStormGuard(StormGuard):
    def __init__(self) -> None:
        super().__init__()
        self.halt_reasons: list[str] = []

    def trigger_halt(self, reason: str) -> None:
        self.halt_reasons.append(reason)
        super().trigger_halt(reason)


def make_intent(inputs):
    return OrderIntent(
        intent_id=1,
        strategy_id=inputs["strategy_id"],
        symbol=inputs["symbol"],
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=452_130_000,
        qty=1,
    )


def clean_tick(storm_guard):
    """One tick with nothing wrong in the market; drawdown is passed only where update() still takes it."""
    if "drawdown_bps" in inspect.signature(StormGuard.update).parameters:
        return storm_guard.update(drawdown_bps=0, latency_us=0, feed_gap_s=0.0)
    return storm_guard.update(latency_us=0, feed_gap_s=0.0)


def controlled_restart(system, service):
    """Restart the way the supervisor's clean-exit branch does; the flag exists only where the fix added it."""
    params = inspect.signature(HFTSystem._try_restart_service).parameters
    extra = {"count_attempt": False} if "count_attempt" in params else {}
    system._try_restart_service(service, "component", lambda: None, **extra)


def latched_probe(inputs, clock):
    """Latch the stop with a loss past the configured limit, then feed clean ticks; report whether HALT held."""
    validator = DailyLossLimitValidator(inputs["limits"], None)
    storm_guard = StormGuard()
    engine = object.__new__(RiskEngine)
    engine.validators = [validator]
    engine.storm_guard = storm_guard
    engine._notification_dispatcher = None
    validator.record_pnl(inputs["strategy_id"], -inputs["latched_probe_loss_ntd"] * PRICE_SCALE)
    validator.check(make_intent(inputs))
    engine._check_daily_loss_halt()
    latched = bool(validator.halt_triggered) and storm_guard.state == StormGuardState.HALT
    held = latched
    for _cycle in range(int(inputs["cycles"])):
        clock.now_s += float(inputs["cycle_seconds"])
        for _tick in range(int(inputs["clean_ticks_per_cycle"])):
            clean_tick(storm_guard)
        held = held and storm_guard.state == StormGuardState.HALT
        engine._check_daily_loss_halt()
    return latched, held


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    clock = Clock(start_s=1_000_000.0)
    with (
        mock.patch("time.monotonic", side_effect=clock.monotonic),
        mock.patch("hft_platform.core.timebase.now_s", side_effect=lambda: clock.now_s),
        mock.patch("hft_platform.core.timebase.now_ns", side_effect=lambda: int(clock.now_s * 1e9)),
    ):
        validator = DailyLossLimitValidator(inputs["limits"], None)
        storm_guard = SpyStormGuard()
        engine = object.__new__(RiskEngine)
        engine.validators = [validator]
        engine.storm_guard = storm_guard
        engine._notification_dispatcher = None

        validator.record_pnl(inputs["strategy_id"], -inputs["realized_loss_ntd"] * PRICE_SCALE)
        ok, _reason = validator.check(make_intent(inputs))
        intent_rejected = ok is False
        engine._check_daily_loss_halt()
        latched_at_start = bool(validator.halt_triggered)

        system = object.__new__(HFTSystem)
        system.storm_guard = storm_guard
        system._task_restart_attempts = {}
        system._task_restart_until_s = {}
        system._task_started_at = {}
        system._task_restart_base_delay_s = 1.0
        system._task_restart_max_delay_s = 30.0
        system._task_restart_max_attempts = int(inputs["restart_max_attempts"])
        started: list[str] = []
        system._start_service = lambda name, coro: started.append(name)

        deescalations = 0
        escalations = 0
        for _cycle in range(int(inputs["cycles"])):
            clock.now_s += float(inputs["cycle_seconds"])
            before_ticks = storm_guard.state
            for _tick in range(int(inputs["clean_ticks_per_cycle"])):
                clean_tick(storm_guard)
            after_ticks = storm_guard.state
            if before_ticks == StormGuardState.HALT and after_ticks != StormGuardState.HALT:
                deescalations += 1
                controlled_restart(system, inputs["restart_service"])
            engine._check_daily_loss_halt()
            if after_ticks != StormGuardState.HALT and storm_guard.state == StormGuardState.HALT:
                escalations += 1

        probe_latched, probe_held = latched_probe(inputs, clock)

    crash_loop = any("crash-loop" in reason for reason in storm_guard.halt_reasons)
    chain = _rig.Chain()
    chain.mark("hard_limit_latched_by_realized_loss", latched_at_start)
    chain.mark("halt_deescalated_on_clean_ticks_while_latched", deescalations > 0)
    chain.mark("rehalted_by_latched_daily_loss_flag", deescalations > 0 and escalations > 0)
    chain.mark("restart_budget_exhausted_by_controlled_restarts", crash_loop)
    _rig.emit(
        SRC,
        chain,
        {
            "false_crash_loop_halt": crash_loop,
            "intent_rejected_at_670_ntd": intent_rejected,
            "probe_past_the_limit_latched": probe_latched,
            "latched_halt_held_through_clean_ticks": probe_held,
        },
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
