"""MomentumBounceStrategy guards, trailing-stop exits and cancel-then-exit sequencing."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from hft_platform.contracts.execution import OrderStatus
from hft_platform.contracts.strategy import TIF, IntentType, Side
from hft_platform.strategies import momentum_bounce
from hft_platform.strategies.momentum_bounce import MomentumBounceStrategy
from tests.unit.strategies.bounce_support import (
    JUMP_NS,
    ONE_SEC,
    SYMBOL,
    fill,
    make_ctx,
    order,
    px,
    seed,
    stats,
    summary,
)


def strategy(**overrides) -> MomentumBounceStrategy:
    params = {
        "symbols": [SYMBOL],
        "session_start_sec": 0,
        "session_end_sec": 86400,
        "lookback_ns": 60 * ONE_SEC,
        "trigger_sigma": 3.0,
        "max_hold_ns": 300 * ONE_SEC,
        "stop_loss_pts": 10,
        "trailing_stop_pts": 6,
    }
    params.update(overrides)
    return MomentumBounceStrategy(**params)


def open_position(mom, ctx, long=True, match_ts_ns=JUMP_NS):
    seed(mom, ctx)
    points = 33_060 if long else 32_940
    entry = mom.handle_event(ctx, stats(JUMP_NS, points=points))
    mom.handle_event(ctx, fill(Side.BUY if long else Side.SELL, px(points), match_ts_ns))
    return entry


def test_the_move_direction_is_followed():
    up = strategy()
    entry = open_position(up, make_ctx(), long=True)
    assert summary(entry) == [(IntentType.NEW, Side.BUY, px(33_060) + 5_000, TIF.IOC)]
    assert up._state[SYMBOL] == "positioned"

    down = strategy()
    entry = open_position(down, make_ctx(), long=False)
    assert summary(entry) == [(IntentType.NEW, Side.SELL, px(32_940) - 5_000, TIF.IOC)]
    assert down._direction[SYMBOL] == -1


@pytest.mark.parametrize("blocker", ["cooldown", "session", "position", "no_price"])
def test_entry_is_withheld_while_a_guard_applies(blocker):
    mom = (
        strategy(session_start_sec=20 * 3600, session_end_sec=21 * 3600, utc_offset_sec=0)
        if blocker == "session"
        else strategy()
    )
    ctx = make_ctx(position=1 if blocker == "position" else 0)
    seed(mom, ctx)
    jump = stats(JUMP_NS, points=33_060, best_ask=0) if blocker == "no_price" else stats(JUMP_NS, points=33_060)
    if blocker == "cooldown":
        mom._next_allowed_ts[SYMBOL] = JUMP_NS + 1

    assert mom.handle_event(ctx, jump) == []
    assert mom._state[SYMBOL] == "idle"


@pytest.mark.parametrize("match_ts_ns", [JUMP_NS + 5_000, 0])
def test_entry_fill_time_replaces_the_signal_time_only_when_reported(match_ts_ns):
    mom = strategy()
    open_position(mom, make_ctx(), match_ts_ns=match_ts_ns)
    assert mom._entry_ts_ns[SYMBOL] == (match_ts_ns or JUMP_NS)
    assert mom._entry_price[SYMBOL] == px(33_060)


def test_fills_while_flat_are_ignored_and_an_exit_side_fill_resets_the_peak():
    mom = strategy()
    ctx = make_ctx()
    assert mom.handle_event(ctx, fill(Side.SELL, px(33_000))) == []
    assert mom._state[SYMBOL] == "idle"

    open_position(mom, ctx)
    mom._peak_pnl_scaled[SYMBOL] = 55_000
    mom.handle_event(ctx, fill(Side.SELL, px(33_063)))
    assert mom._state[SYMBOL] == "idle"
    assert mom._peak_pnl_scaled[SYMBOL] == 0


def test_a_repeat_entry_side_fill_leaves_the_open_position_untouched():
    mom = strategy()
    ctx = make_ctx()
    open_position(mom, ctx)
    mom._peak_pnl_scaled[SYMBOL] = 7_000

    assert mom.handle_event(ctx, fill(Side.BUY, px(33_061))) == []

    assert mom._state[SYMBOL] == "positioned"
    assert mom._direction[SYMBOL] == 1
    assert mom._peak_pnl_scaled[SYMBOL] == 7_000


def test_a_dead_entry_order_clears_the_attempt_and_the_peak():
    mom = strategy()
    ctx = make_ctx()
    seed(mom, ctx)
    mom.handle_event(ctx, stats(JUMP_NS, points=33_060))
    mom._peak_pnl_scaled[SYMBOL] = 12_000

    mom.handle_event(ctx, order(OrderStatus.CANCELLED, Side.BUY, "entry-1"))

    assert mom._state[SYMBOL] == "idle"
    assert mom._peak_pnl_scaled[SYMBOL] == 0


@pytest.mark.parametrize(
    ("long", "path", "reason", "expects_exit"),
    [
        (True, [33_070, 33_063], "trailing", True),
        (True, [33_070, 33_065], None, False),
        (True, [33_049], "hard_sl", True),
        (True, [33_051], None, False),
        (False, [32_930, 32_937], "trailing", True),
        (False, [32_950], "hard_sl", True),
    ],
)
def test_trailing_and_hard_stops_close_the_position_at_the_touch(long, path, reason, expects_exit, monkeypatch):
    log = MagicMock()
    monkeypatch.setattr(momentum_bounce, "logger", log)
    mom = strategy()
    ctx = make_ctx()
    open_position(mom, ctx, long=long)
    last = []
    for step, points in enumerate(path, start=1):
        last = mom.handle_event(ctx, stats(JUMP_NS + step * ONE_SEC, points=points))

    if not expects_exit:
        assert last == []
        return
    if long:
        assert summary(last) == [(IntentType.NEW, Side.SELL, px(path[-1]) - 5_000, TIF.IOC)]
    else:
        assert summary(last) == [(IntentType.NEW, Side.BUY, px(path[-1]) + 5_000, TIF.IOC)]
    trigger = next(c for c in log.info.call_args_list if c.args[0] == "momentum_exit_trigger")
    assert trigger.kwargs["reason"] == reason


def test_a_position_held_past_the_limit_is_closed_with_the_timeout_reason(monkeypatch):
    log = MagicMock()
    monkeypatch.setattr(momentum_bounce, "logger", log)
    mom = strategy()
    ctx = make_ctx()
    open_position(mom, ctx)

    intents = mom.handle_event(ctx, stats(JUMP_NS + 300 * ONE_SEC, points=33_061))

    assert summary(intents) == [(IntentType.NEW, Side.SELL, px(33_061) - 5_000, TIF.IOC)]
    reasons = [c.kwargs["reason"] for c in log.info.call_args_list if c.args[0] == "momentum_exit_trigger"]
    assert reasons == ["timeout"]


def test_exit_marks_to_the_mid_when_the_touch_side_is_empty():
    long = strategy()
    ctx = make_ctx()
    open_position(long, ctx)
    exit_long = long.handle_event(ctx, stats(JUMP_NS + ONE_SEC, points=33_000, best_bid=0))
    assert exit_long == []
    assert long._aggressive_exit_inflight[SYMBOL] is False
    assert long._state[SYMBOL] == "positioned"

    short = strategy()
    open_position(short, make_ctx(), long=False)
    short._exit_order_id[SYMBOL] = "resting"
    cancel = short.handle_event(make_ctx(), stats(JUMP_NS + ONE_SEC, points=33_000, best_ask=0))
    assert [(i.intent_type, i.target_order_id) for i in cancel] == [(IntentType.CANCEL, "resting")]


def test_exit_does_nothing_without_an_entry_price_or_any_usable_mark():
    mom = strategy()
    ctx = make_ctx()
    seed(mom, ctx)
    mom.handle_event(ctx, stats(JUMP_NS, points=33_060))
    mom._state[SYMBOL] = "positioned"
    assert mom.handle_event(ctx, stats(JUMP_NS + ONE_SEC, points=33_000)) == []

    mom._entry_price[SYMBOL] = px(33_060)
    mom._entry_ts_ns[SYMBOL] = JUMP_NS
    mom._exit_order_id[SYMBOL] = "resting"
    dead_book = stats(JUMP_NS + 400 * ONE_SEC, best_bid=0, best_ask=0, mid_x2=1)
    assert mom.handle_event(ctx, dead_book) == []
    assert mom._exit_order_id[SYMBOL] == "resting"


def test_a_resting_exit_is_cancelled_first_then_the_position_is_closed_at_the_touch():
    mom = strategy()
    ctx = make_ctx()
    open_position(mom, ctx)
    mom._exit_order_id[SYMBOL] = "resting"

    first = mom.handle_event(ctx, stats(JUMP_NS + ONE_SEC, points=33_040))
    assert [(i.intent_type, i.target_order_id) for i in first] == [(IntentType.CANCEL, "resting")]
    assert mom._pending_force_close[SYMBOL] is True
    assert mom._exit_order_id[SYMBOL] == ""

    second = mom.handle_event(ctx, stats(JUMP_NS + 2 * ONE_SEC, points=33_040))
    assert summary(second) == [(IntentType.NEW, Side.SELL, px(33_040) - 5_000, TIF.IOC)]


def test_no_second_exit_is_sent_while_one_is_awaited():
    mom = strategy()
    ctx = make_ctx()
    open_position(mom, ctx)
    first = mom.handle_event(ctx, stats(JUMP_NS + ONE_SEC, points=33_040))
    assert len(first) == 1
    assert mom._awaiting_exit_order[SYMBOL] is True
    assert mom.handle_event(ctx, stats(JUMP_NS + 2 * ONE_SEC, points=33_039)) == []
