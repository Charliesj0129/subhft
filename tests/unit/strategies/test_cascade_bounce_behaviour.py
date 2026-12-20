"""CascadeBounceStrategy entry, take-profit, stop-out and order-feedback state machine."""

from __future__ import annotations

import pytest

from hft_platform.contracts.execution import OrderStatus
from hft_platform.contracts.strategy import TIF, IntentType, Side
from hft_platform.strategies.cascade_bounce import CascadeBounceStrategy, _PriceEntry
from tests.unit.strategies.bounce_support import (
    JUMP_NS,
    ONE_SEC,
    PTS,
    START_NS,
    SYMBOL,
    fill,
    make_ctx,
    order,
    px,
    seed,
    stats,
    summary,
)


def strategy(**overrides) -> CascadeBounceStrategy:
    params = {
        "symbols": [SYMBOL],
        "session_start_sec": 0,
        "session_end_sec": 86400,
        "lookback_ns": 60 * ONE_SEC,
        "trigger_sigma": 3.0,
        "max_hold_ns": 300 * ONE_SEC,
        "stop_loss_pts": 6,
        "take_profit_pts": 8,
    }
    params.update(overrides)
    return CascadeBounceStrategy(**params)


def enter_long(cbs, ctx, entry_points=32_940, match_ts_ns=JUMP_NS + 1):
    seed(cbs, ctx)
    entry = cbs.handle_event(ctx, stats(JUMP_NS, points=entry_points))
    take_profit = cbs.handle_event(ctx, fill(Side.BUY, px(entry_points), match_ts_ns))
    return entry, take_profit


def enter_short(cbs, ctx, entry_points=33_060, match_ts_ns=JUMP_NS + 1):
    seed(cbs, ctx)
    entry = cbs.handle_event(ctx, stats(JUMP_NS, points=entry_points))
    take_profit = cbs.handle_event(ctx, fill(Side.SELL, px(entry_points), match_ts_ns))
    return entry, take_profit


def test_volatility_needs_two_samples():
    cbs = strategy()
    assert cbs._rolling_rms_point_change([]) == 0.0
    assert cbs._rolling_rms_point_change([_PriceEntry(1, 20_000)]) == 0.0
    window = [_PriceEntry(1, 0), _PriceEntry(2, 40_000), _PriceEntry(3, 40_000)]
    assert cbs._rolling_rms_point_change(window) == pytest.approx((40_000**2 / 2) ** 0.5 / 20_000)


def test_a_book_without_a_mid_price_is_ignored():
    cbs = strategy()
    cbs.handle_event(make_ctx(), stats(START_NS, mid_x2=0))
    assert list(cbs._price_buf[SYMBOL]) == []


def test_a_drop_enters_long_at_the_ask_and_an_up_move_enters_short_at_the_bid():
    cbs = strategy()
    entry, _ = enter_long(cbs, make_ctx())
    assert summary(entry) == [(IntentType.NEW, Side.BUY, px(32_940) + 5_000, TIF.IOC)]
    assert cbs._state[SYMBOL] == "exit_live"
    assert cbs._direction[SYMBOL] == 1

    other = strategy()
    entry, _ = enter_short(other, make_ctx())
    assert summary(entry) == [(IntentType.NEW, Side.SELL, px(33_060) - 5_000, TIF.IOC)]
    assert other._direction[SYMBOL] == -1


@pytest.mark.parametrize(
    ("blocker", "kwargs"),
    [
        ("cooldown", {}),
        ("position", {"position": 1}),
        ("wide_spread", {}),
        ("no_aggressive_price", {}),
        ("thin_history", {}),
    ],
)
def test_entry_is_withheld_while_a_guard_applies(blocker, kwargs):
    cbs = strategy()
    ctx = make_ctx(kwargs.get("position", 0))
    if blocker == "thin_history":
        for i in range(3):
            cbs.handle_event(ctx, stats(START_NS + i * ONE_SEC))
        assert cbs.handle_event(ctx, stats(JUMP_NS, points=32_940)) == []
        return
    seed(cbs, ctx)
    jump = stats(JUMP_NS, points=32_940)
    if blocker == "cooldown":
        cbs._init_symbol(SYMBOL)
        cbs._next_allowed_ts[SYMBOL] = JUMP_NS + 1
    if blocker == "wide_spread":
        jump = stats(JUMP_NS, points=32_940, spread=4 * PTS)
    if blocker == "no_aggressive_price":
        jump = stats(JUMP_NS, points=32_940, best_ask=0)
    assert cbs.handle_event(ctx, jump) == []
    assert cbs._state[SYMBOL] == "idle"


def test_take_profit_sits_beyond_the_entry_fill_and_the_fill_time_replaces_the_signal_time():
    cbs = strategy()
    ctx = make_ctx()
    _, take_profit = enter_long(cbs, ctx, match_ts_ns=JUMP_NS + 777)
    assert summary(take_profit) == [(IntentType.NEW, Side.SELL, px(32_940) + 8 * PTS, TIF.LIMIT)]
    assert cbs._entry_ts_ns[SYMBOL] == JUMP_NS + 777
    assert cbs._awaiting_exit_order[SYMBOL] is True

    other = strategy()
    _, take_profit = enter_short(other, make_ctx(), match_ts_ns=0)
    assert summary(take_profit) == [(IntentType.NEW, Side.BUY, px(33_060) - 8 * PTS, TIF.LIMIT)]
    assert other._entry_ts_ns[SYMBOL] == JUMP_NS


def test_short_take_profit_never_goes_below_one_point():
    cbs = strategy(take_profit_pts=50)
    _, take_profit = enter_short(cbs, make_ctx(), entry_points=33_060)
    cbs2 = strategy(take_profit_pts=50)
    ctx = make_ctx()
    seed(cbs2, ctx)
    cbs2.handle_event(ctx, stats(JUMP_NS, points=33_060))
    low = cbs2.handle_event(ctx, fill(Side.SELL, px(20)))
    assert summary(low) == [(IntentType.NEW, Side.BUY, PTS, TIF.LIMIT)]
    assert summary(take_profit) == [(IntentType.NEW, Side.BUY, px(33_060) - 50 * PTS, TIF.LIMIT)]


def test_a_zero_priced_entry_fill_places_no_take_profit():
    cbs = strategy()
    ctx = make_ctx()
    seed(cbs, ctx)
    cbs.handle_event(ctx, stats(JUMP_NS, points=32_940))
    assert cbs.handle_event(ctx, fill(Side.BUY, 0)) == []
    assert cbs._state[SYMBOL] == "exit_live"


def test_fills_and_orders_are_ignored_while_flat():
    cbs = strategy()
    ctx = make_ctx()
    assert cbs.handle_event(ctx, fill(Side.BUY, px(33_000))) == []
    assert cbs.handle_event(ctx, order(OrderStatus.SUBMITTED, Side.SELL)) == []
    assert cbs._state[SYMBOL] == "idle"


@pytest.mark.parametrize(
    ("status", "side", "filled_qty", "expect_reset"),
    [
        (OrderStatus.CANCELLED, Side.BUY, 0, True),
        (OrderStatus.FAILED, Side.BUY, 0, True),
        (OrderStatus.CANCELLED, Side.BUY, 1, False),
        (OrderStatus.CANCELLED, Side.SELL, 0, False),
        (OrderStatus.SUBMITTED, Side.BUY, 0, False),
    ],
)
def test_only_a_dead_unfilled_entry_order_resets_the_attempt(status, side, filled_qty, expect_reset):
    cbs = strategy()
    ctx = make_ctx()
    seed(cbs, ctx)
    cbs.handle_event(ctx, stats(JUMP_NS, points=32_940))
    assert cbs._state[SYMBOL] == "awaiting_entry_fill"

    cbs.handle_event(ctx, order(status, side, "entry-1", filled_qty))

    assert (cbs._state[SYMBOL] == "idle") is expect_reset
    assert (cbs._direction[SYMBOL] == 0) is expect_reset
    if expect_reset:
        assert cbs._entry_price[SYMBOL] == 0 and cbs._entry_ts_ns[SYMBOL] == 0


def test_exit_order_acknowledgement_is_tracked_and_its_fill_closes_the_round_trip_with_a_cooldown():
    cbs = strategy()
    ctx = make_ctx()
    enter_long(cbs, ctx)

    cbs.handle_event(ctx, order(OrderStatus.SUBMITTED, Side.SELL, "exit-1"))
    assert cbs._exit_order_id[SYMBOL] == "exit-1"
    assert cbs._awaiting_exit_order[SYMBOL] is False

    cbs.handle_event(ctx, order(OrderStatus.SUBMITTED, Side.SELL, "other"))
    assert cbs._exit_order_id[SYMBOL] == "exit-1"

    cbs.handle_event(ctx, order(OrderStatus.FILLED, Side.SELL, "exit-1"))
    assert cbs._state[SYMBOL] == "idle"
    assert cbs._direction[SYMBOL] == 0
    assert cbs._next_allowed_ts[SYMBOL] == JUMP_NS + 1 + 300 * ONE_SEC

    seed_again = stats(JUMP_NS + 10 * ONE_SEC, points=32_000)
    assert cbs.handle_event(ctx, seed_again) == []


def test_a_cancelled_resting_exit_returns_to_positioned_and_an_exit_side_fill_closes_it():
    cbs = strategy()
    ctx = make_ctx()
    enter_long(cbs, ctx)
    cbs.handle_event(ctx, order(OrderStatus.SUBMITTED, Side.SELL, "exit-1"))

    cbs.handle_event(ctx, order(OrderStatus.CANCELLED, Side.SELL, "exit-1"))
    assert cbs._state[SYMBOL] == "positioned"
    assert cbs._exit_order_id[SYMBOL] == ""

    cbs.handle_event(ctx, fill(Side.SELL, px(32_948)))
    assert cbs._state[SYMBOL] == "idle"


def test_an_exit_order_that_dies_unfilled_forces_a_market_style_close_on_the_next_book():
    cbs = strategy()
    ctx = make_ctx()
    enter_long(cbs, ctx)

    cbs.handle_event(ctx, order(OrderStatus.CANCELLED, Side.SELL, "exit-1"))
    assert cbs._pending_force_close[SYMBOL] is True
    assert cbs._awaiting_exit_order[SYMBOL] is False

    intents = cbs.handle_event(ctx, stats(JUMP_NS + ONE_SEC, points=32_950))
    assert summary(intents) == [(IntentType.NEW, Side.SELL, px(32_950) - 5_000, TIF.IOC)]
    assert cbs._aggressive_exit_inflight[SYMBOL] is True
    assert cbs._pending_force_close[SYMBOL] is False

    assert cbs.handle_event(ctx, stats(JUMP_NS + 2 * ONE_SEC, points=32_950)) == []


@pytest.mark.parametrize(
    ("direction_long", "mark_points", "elapsed_ns", "expects_exit"),
    [
        (True, 32_934, 10 * ONE_SEC, True),
        (True, 32_935, 10 * ONE_SEC, False),
        (True, 32_940, 300 * ONE_SEC, True),
        (False, 33_066, 10 * ONE_SEC, True),
        (False, 33_065, 10 * ONE_SEC, False),
    ],
)
def test_stop_loss_and_max_hold_trigger_an_aggressive_exit(direction_long, mark_points, elapsed_ns, expects_exit):
    cbs = strategy()
    ctx = make_ctx()
    entry_points = 32_940 if direction_long else 33_060
    (enter_long if direction_long else enter_short)(cbs, ctx, entry_points=entry_points, match_ts_ns=JUMP_NS)
    cbs.handle_event(ctx, order(OrderStatus.SUBMITTED, Side.SELL if direction_long else Side.BUY, "exit-1"))
    cbs.handle_event(ctx, order(OrderStatus.CANCELLED, Side.SELL if direction_long else Side.BUY, "exit-1"))
    cbs._pending_force_close[SYMBOL] = False
    cbs._awaiting_exit_order[SYMBOL] = False

    intents = cbs.handle_event(ctx, stats(JUMP_NS + elapsed_ns, points=mark_points))

    if not expects_exit:
        assert intents == []
        return
    if direction_long:
        assert summary(intents) == [(IntentType.NEW, Side.SELL, px(mark_points) - 5_000, TIF.IOC)]
    else:
        assert summary(intents) == [(IntentType.NEW, Side.BUY, px(mark_points) + 5_000, TIF.IOC)]


def test_stop_loss_cancels_the_resting_take_profit_before_exiting():
    cbs = strategy()
    ctx = make_ctx()
    enter_long(cbs, ctx, match_ts_ns=JUMP_NS)
    cbs.handle_event(ctx, order(OrderStatus.SUBMITTED, Side.SELL, "exit-1"))

    intents = cbs.handle_event(ctx, stats(JUMP_NS + ONE_SEC, points=32_900))

    assert [(i.intent_type, i.target_order_id) for i in intents] == [(IntentType.CANCEL, "exit-1")]
    assert cbs._pending_force_close[SYMBOL] is True
    assert cbs._state[SYMBOL] == "positioned"

    exit_intents = cbs.handle_event(ctx, stats(JUMP_NS + 2 * ONE_SEC, points=32_900))
    assert summary(exit_intents) == [(IntentType.NEW, Side.SELL, px(32_900) - 5_000, TIF.IOC)]


def test_exit_waits_while_an_exit_order_is_already_awaited():
    cbs = strategy()
    ctx = make_ctx()
    enter_long(cbs, ctx, match_ts_ns=JUMP_NS)
    assert cbs._awaiting_exit_order[SYMBOL] is True
    assert cbs.handle_event(ctx, stats(JUMP_NS + ONE_SEC, points=32_900)) == []


def rest_a_take_profit(cbs, ctx):
    cbs.handle_event(ctx, order(OrderStatus.SUBMITTED, Side.SELL, "exit-1"))


@pytest.mark.parametrize(
    ("mid_points", "expects_cancel"),
    [(32_900, True), (32_941, False)],
)
def test_exit_marks_to_the_mid_when_the_bid_is_empty(mid_points, expects_cancel):
    cbs = strategy()
    ctx = make_ctx()
    enter_long(cbs, ctx, match_ts_ns=JUMP_NS)
    rest_a_take_profit(cbs, ctx)

    intents = cbs.handle_event(ctx, stats(JUMP_NS + ONE_SEC, points=mid_points, best_bid=0))

    assert [(i.intent_type, i.target_order_id) for i in intents] == (
        [(IntentType.CANCEL, "exit-1")] if expects_cancel else []
    )


def test_exit_marks_a_short_to_the_mid_when_the_ask_is_empty():
    cbs = strategy()
    ctx = make_ctx()
    enter_short(cbs, ctx, match_ts_ns=JUMP_NS)
    cbs.handle_event(ctx, order(OrderStatus.SUBMITTED, Side.BUY, "exit-1"))

    intents = cbs.handle_event(ctx, stats(JUMP_NS + ONE_SEC, points=33_100, best_ask=0))

    assert [(i.intent_type, i.target_order_id) for i in intents] == [(IntentType.CANCEL, "exit-1")]


def test_exit_does_nothing_without_an_entry_price_or_any_usable_mark():
    cbs = strategy()
    ctx = make_ctx()
    seed(cbs, ctx)
    cbs.handle_event(ctx, stats(JUMP_NS, points=32_940))
    cbs._state[SYMBOL] = "positioned"
    assert cbs.handle_event(ctx, stats(JUMP_NS + ONE_SEC, points=32_000)) == []

    cbs._entry_price[SYMBOL] = px(32_940)
    cbs._entry_ts_ns[SYMBOL] = JUMP_NS
    dead_book = stats(JUMP_NS + 2 * ONE_SEC, best_bid=0, best_ask=0, mid_x2=1)
    assert cbs.handle_event(ctx, dead_book) == []


@pytest.mark.parametrize("long", [True, False])
def test_an_aggressive_exit_needs_a_price_on_the_side_it_hits(long):
    cbs = strategy()
    ctx = make_ctx()
    (enter_long if long else enter_short)(cbs, ctx, match_ts_ns=JUMP_NS)
    cbs._awaiting_exit_order[SYMBOL] = False
    before = len(cbs._generated_intents)

    cbs._emit_aggressive_exit(SYMBOL, 0 if long else px(33_000), px(33_001) if long else 0)

    assert len(cbs._generated_intents) == before
    assert cbs._aggressive_exit_inflight[SYMBOL] is False
    assert cbs._awaiting_exit_order[SYMBOL] is False


def test_an_unusable_mark_and_a_resting_exit_leave_the_position_alone():
    cbs = strategy()
    ctx = make_ctx()
    enter_long(cbs, ctx, match_ts_ns=JUMP_NS)
    rest_a_take_profit(cbs, ctx)

    dead_book = stats(JUMP_NS + 400 * ONE_SEC, best_bid=0, best_ask=0, mid_x2=1)

    assert cbs.handle_event(ctx, dead_book) == []
    assert cbs._exit_order_id[SYMBOL] == "exit-1"
    assert cbs._state[SYMBOL] == "exit_live"


def test_a_session_that_wraps_midnight_admits_both_ends_and_rejects_the_gap():
    cbs = strategy(session_start_sec=20 * 3600, session_end_sec=4 * 3600, utc_offset_sec=0)
    assert cbs._in_session(21 * 3600 * ONE_SEC) is True
    assert cbs._in_session(3 * 3600 * ONE_SEC) is True
    assert cbs._in_session(12 * 3600 * ONE_SEC) is False


def test_no_entry_is_taken_outside_the_session():
    cbs = strategy(session_start_sec=20 * 3600, session_end_sec=21 * 3600, utc_offset_sec=0)
    ctx = make_ctx()
    seed(cbs, ctx)
    assert cbs.handle_event(ctx, stats(JUMP_NS, points=32_940)) == []
    assert cbs._state[SYMBOL] == "idle"


def test_book_updates_are_inert_while_an_entry_fill_is_awaited():
    cbs = strategy()
    ctx = make_ctx()
    seed(cbs, ctx)
    cbs.handle_event(ctx, stats(JUMP_NS, points=32_940))
    assert cbs._state[SYMBOL] == "awaiting_entry_fill"
    assert cbs.handle_event(ctx, stats(JUMP_NS + ONE_SEC, points=32_000)) == []
    assert cbs._state[SYMBOL] == "awaiting_entry_fill"


def test_a_repeat_entry_side_fill_after_entry_does_not_close_the_trade():
    cbs = strategy()
    ctx = make_ctx()
    enter_long(cbs, ctx, match_ts_ns=JUMP_NS)
    assert cbs.handle_event(ctx, fill(Side.BUY, px(32_941))) == []
    assert cbs._state[SYMBOL] == "exit_live"
    assert cbs._direction[SYMBOL] == 1


@pytest.mark.parametrize(
    ("status", "order_id", "filled_qty"),
    [
        (OrderStatus.FILLED, "exit-1", 1),
        (OrderStatus.PARTIALLY_FILLED, "exit-2", 0),
        (OrderStatus.PARTIALLY_FILLED, "exit-1", 0),
    ],
)
def test_non_terminal_or_foreign_exit_side_orders_do_not_change_state(status, order_id, filled_qty):
    cbs = strategy()
    ctx = make_ctx()
    enter_long(cbs, ctx, match_ts_ns=JUMP_NS)
    cbs._awaiting_exit_order[SYMBOL] = False
    cbs._exit_order_id[SYMBOL] = "exit-1"
    cbs._state[SYMBOL] = "positioned"
    if status == OrderStatus.FILLED:
        cbs._exit_order_id[SYMBOL] = "other"

    cbs.handle_event(ctx, order(status, Side.SELL, order_id, filled_qty))

    assert cbs._state[SYMBOL] == "positioned"
    assert cbs._direction[SYMBOL] == 1


def test_filled_exit_side_order_with_quantity_is_not_mistaken_for_a_dead_exit():
    cbs = strategy()
    ctx = make_ctx()
    enter_long(cbs, ctx, match_ts_ns=JUMP_NS)
    assert cbs._awaiting_exit_order[SYMBOL] is True

    cbs.handle_event(ctx, order(OrderStatus.FILLED, Side.SELL, "exit-9", filled_qty=1))

    assert cbs._pending_force_close[SYMBOL] is False
    assert cbs._awaiting_exit_order[SYMBOL] is True


def test_a_second_aggressive_exit_is_suppressed_while_one_is_in_flight():
    cbs = strategy()
    ctx = make_ctx()
    enter_short(cbs, ctx, match_ts_ns=JUMP_NS)
    cbs._awaiting_exit_order[SYMBOL] = False
    before = len(cbs._generated_intents)
    cbs._emit_aggressive_exit(SYMBOL, px(33_000), px(33_001))
    assert len(cbs._generated_intents) == before + 1
    assert cbs._generated_intents[-1].side == Side.BUY and cbs._generated_intents[-1].price == px(33_001)
    cbs._emit_aggressive_exit(SYMBOL, px(33_000), px(33_001))
    assert len(cbs._generated_intents) == before + 1
