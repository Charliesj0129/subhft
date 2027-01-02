"""A clock that jumps or a state file that cannot be trusted must not hand out a fresh daily-loss budget.

The day's loss ends at 05:00 Taipei. Before this, a wall clock that stepped over 05:00 and back, a damaged
state file, or a restart on a clock one day slow each set the day's loss to zero and let opening orders through.
Now each one holds HALT until an operator releases ``daily_loss_unknown``, and the loss is kept meanwhile.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.core import timebase
from hft_platform.risk import daily_loss_state, manual_latches
from hft_platform.risk.storm_guard import StormGuard, StormGuardState
from hft_platform.risk.validators import DailyLossLimitValidator
from hft_platform.services.system import HFTSystem

SECOND = 1_000_000_000
LOSS = -14_000 * 10_000
TAIPEI = ZoneInfo("Asia/Taipei")
UNKNOWN = "daily_loss_unknown"


class _Clock:
    """The wall clock and the monotonic clock, moved together or apart."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, start: dt.datetime) -> None:
        self.wall = int(start.timestamp()) * SECOND
        self.mono = 5_000 * SECOND
        monkeypatch.setattr(timebase, "now_ns", lambda: self.wall)
        monkeypatch.setattr(timebase, "monotonic_ns", lambda: self.mono)

    def run(self, seconds: int) -> None:
        self.wall += seconds * SECOND
        self.mono += seconds * SECOND

    def step(self, seconds: int) -> None:
        self.wall += seconds * SECOND


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    return _Clock(monkeypatch, dt.datetime(2027, 1, 6, 4, 50, tzinfo=TAIPEI))


def _boot() -> HFTSystem:
    """The part of HFTSystem that restores the daily loss and the latches, as run() orders it."""
    config = {"global_defaults": {}, "intraday_pnl": {"hard_limit_ntd": 15000, "soft_limit_ntd": 500}}
    system = object.__new__(HFTSystem)
    guard = StormGuard()
    guard.metrics = None
    system.storm_guard = guard
    system.risk_engine = SimpleNamespace(validators=[DailyLossLimitValidator(config)])
    system._restore_daily_loss_state()
    system._apply_manual_latches(manual_latches.active())
    return system


def _loss_of(system: HFTSystem) -> int:
    return sum(system._daily_loss_validator().export_state()["accumulated"].values())


async def _one_tick(system: HFTSystem) -> None:
    """A tick and the save it may leave running: closing the loop here would cancel a save no thread has picked up."""
    await system._sync_manual_latches()
    if system._daily_loss_save is not None and not system._daily_loss_save.done():
        await asyncio.wait({system._daily_loss_save})


def _tick(system: HFTSystem) -> None:
    """One supervise tick: a complete valuation of a flat book, then the latches."""
    system._daily_loss_validator().update_unrealized(0, complete=True)
    asyncio.run(_one_tick(system))


def _lose(system: HFTSystem) -> None:
    _tick(system)
    system._daily_loss_validator().record_pnl("R47", LOSS)
    _tick(system)


def _release() -> None:
    token = manual_latches.tokens()[UNKNOWN]
    assert manual_latches.release(UNKNOWN, token=token, reason="clock checked", actor="cli:op")


def _order(kind: IntentType) -> OrderIntent:
    return OrderIntent(
        intent_id=1,
        strategy_id="R47",
        symbol="TMFA7",
        intent_type=kind,
        side=Side.SELL,
        price=0 if kind == IntentType.FORCE_FLAT else 23_000 * 10_000,
        qty=1,
        tif=TIF.IOC,
        target_order_id="1" if kind == IntentType.CANCEL else None,
    )


def test_a_clock_that_steps_over_0500_and_back_keeps_the_loss_and_halts(clock: _Clock) -> None:
    system = _boot()
    _lose(system)
    clock.step(3600)
    _tick(system)
    assert system.storm_guard.state == StormGuardState.HALT
    assert UNKNOWN in manual_latches.active()
    clock.step(-3600)
    _tick(system)
    assert _loss_of(system) == LOSS
    assert system.storm_guard.state == StormGuardState.HALT


def test_a_damaged_state_file_at_boot_halts_until_released_and_is_kept(clock: _Clock) -> None:
    _lose(_boot())
    path = daily_loss_state.state_path()
    path.write_text("{torn", encoding="utf-8")
    system = _boot()
    assert system.storm_guard.state == StormGuardState.HALT
    assert manual_latches.active() == {UNKNOWN: "STATE_UNREADABLE"}
    _tick(system)
    assert [p.read_text(encoding="utf-8") for p in path.parent.glob(path.name + ".unreadable.*")] == ["{torn"]
    # A second restart does not release it, although the state file is readable again.
    assert _boot().storm_guard.state == StormGuardState.HALT


def test_a_boot_on_a_clock_one_day_slow_keeps_the_loss_and_halts(clock: _Clock) -> None:
    _lose(_boot())
    clock.step(-86_400)
    system = _boot()
    _tick(system)
    assert _loss_of(system) == LOSS
    assert system.storm_guard.state == StormGuardState.HALT
    clock.step(86_400)
    _tick(system)
    assert _loss_of(system) == LOSS


def test_a_restart_while_the_clock_is_still_wrong_keeps_the_loss(clock: _Clock) -> None:
    system = _boot()
    _lose(system)
    clock.step(3600)
    _tick(system)
    restarted = _boot()
    _tick(restarted)
    assert _loss_of(restarted) == LOSS
    clock.step(-3600)
    _release()
    _tick(restarted)
    assert _loss_of(restarted) == LOSS
    assert manual_latches.active() == {}


def test_a_jump_that_stops_short_of_0500_does_not_end_the_day_early(clock: _Clock) -> None:
    clock.step(-6 * 3600)
    system = _boot()
    _lose(system)
    clock.step(6 * 3600)
    _tick(system)
    clock.run(900)
    _tick(system)
    assert _loss_of(system) == LOSS
    assert UNKNOWN in manual_latches.active()


def test_the_release_ends_the_hold_and_the_next_real_roll_still_works(clock: _Clock) -> None:
    system = _boot()
    _lose(system)
    clock.step(3600)
    _tick(system)
    clock.step(-3600)
    _release()
    _tick(system)
    assert system.storm_guard._manual_latch_hold is False
    assert _loss_of(system) == LOSS
    clock.run(900)
    _tick(system)
    assert _loss_of(system) == 0
    assert manual_latches.active() == {}


def test_a_latch_that_cannot_be_written_still_holds_halt(clock: _Clock, monkeypatch: pytest.MonkeyPatch) -> None:
    def _full_disk(*_args: object, **_kwargs: object) -> bool:
        raise OSError("no space left on device")

    _lose(_boot())
    daily_loss_state.state_path().write_text("{torn", encoding="utf-8")
    monkeypatch.setattr(manual_latches, "activate", _full_disk)
    system = _boot()
    _tick(system)
    assert system.storm_guard.state == StormGuardState.HALT
    assert system._manual_latches_active == {UNKNOWN: "STATE_UNREADABLE"}


@pytest.mark.parametrize("kind", [IntentType.FORCE_FLAT, IntentType.CANCEL])
def test_the_hold_does_not_stop_a_forced_close_or_a_cancel(clock: _Clock, kind: IntentType) -> None:
    system = _boot()
    _lose(system)
    clock.step(3600)
    _tick(system)
    allowed, reason = system.storm_guard.validate(_order(kind))
    assert allowed, reason
    assert not system.storm_guard.validate(_order(IntentType.NEW))[0]


@pytest.mark.parametrize(
    ("start", "hours"),
    [
        pytest.param(dt.datetime(2027, 1, 6, 4, 50), 1, id="winter"),
        pytest.param(dt.datetime(2027, 7, 7, 4, 50), 1, id="summer"),
        pytest.param(dt.datetime(2027, 3, 14, 4, 50), 1, id="us-clock-change"),
        pytest.param(dt.datetime(2027, 1, 9, 4, 50), 72, id="weekend"),
        pytest.param(dt.datetime(2027, 2, 4, 4, 50), 14 * 24, id="lunar-new-year"),
    ],
)
def test_a_real_day_roll_starts_a_new_day_without_a_halt(
    monkeypatch: pytest.MonkeyPatch, start: dt.datetime, hours: int
) -> None:
    clock = _Clock(monkeypatch, start.replace(tzinfo=TAIPEI))
    system = _boot()
    _lose(system)
    for _ in range(hours):
        clock.run(3600)
        _tick(system)
    assert _loss_of(system) == 0
    assert manual_latches.active() == {}
    assert system.storm_guard.state != StormGuardState.HALT


def test_a_restart_after_a_weekend_off_starts_a_new_day_without_a_halt(clock: _Clock) -> None:
    _lose(_boot())
    clock.step(3 * 86_400)
    system = _boot()
    _tick(system)
    assert _loss_of(system) == 0
    assert manual_latches.active() == {}


@pytest.mark.parametrize("seconds", [5, -5, 60, -60])
def test_a_small_clock_correction_does_not_halt(clock: _Clock, seconds: int) -> None:
    system = _boot()
    _lose(system)
    clock.step(seconds)
    _tick(system)
    assert manual_latches.active() == {}
    assert _loss_of(system) == LOSS


def test_small_steps_that_add_up_halt_like_one_large_step(clock: _Clock) -> None:
    system = _boot()
    _lose(system)
    for _ in range(13):
        clock.step(5)
        _tick(system)
    assert UNKNOWN in manual_latches.active()
