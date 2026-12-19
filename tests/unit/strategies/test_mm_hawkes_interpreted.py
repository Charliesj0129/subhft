"""mm_hawkes tracker maths and quoting loop, executed as plain Python so the logic is measured."""

from __future__ import annotations

import math
from types import SimpleNamespace

import pytest

from hft_platform.strategies import mm_hawkes
from tests.unit.strategies.interpreted import load_interpreted


@pytest.fixture(scope="module")
def mm():
    return load_interpreted(mm_hawkes, "mm_hawkes_interpreted")


class FakeHbt:
    """Backtest handle recording every order action and ending the loop after a fixed number of ticks."""

    def __init__(self, ticks, depth, trades_by_tick=None, start_ts=1_000_000_000, step_ns=1_000_000):
        self.ticks = ticks
        self.count = 0
        self.current_timestamp = start_ts
        self.step_ns = step_ns
        self.depth_by_tick = depth if callable(depth) else (lambda count: depth)
        self.trades_by_tick = trades_by_tick or {}
        self.actions = []

    def elapse(self, ns):
        if self.count >= self.ticks:
            return 1
        self.count += 1
        self.current_timestamp += self.step_ns
        return 0

    def depth(self, asset_no):
        return self.depth_by_tick(self.count)

    def last_trades(self, asset_no):
        return self.trades_by_tick.get(self.count, [])

    def clear_last_trades(self, asset_no):
        self.actions.append(("clear_trades", asset_no))

    def cancel(self, asset_no, order_id, wait):
        self.actions.append(("cancel", asset_no, order_id, wait))

    def clear_inactive_orders(self, asset_no):
        self.actions.append(("clear_inactive", asset_no))

    def submit_buy_order(self, asset_no, order_id, price, qty, time_in_force, order_type, wait):
        self.actions.append(("buy", order_id, price, qty, time_in_force, order_type, wait))

    def submit_sell_order(self, asset_no, order_id, price, qty, time_in_force, order_type, wait):
        self.actions.append(("sell", order_id, price, qty, time_in_force, order_type, wait))


def depth(best_bid=100.0, best_ask=101.0, tick_size=1.0):
    return SimpleNamespace(best_bid=best_bid, best_ask=best_ask, tick_size=tick_size)


def orders(hbt):
    return [a for a in hbt.actions if a[0] in ("buy", "sell", "cancel")]


class TestHawkesTracker:
    def test_first_update_records_timestamp_only(self, mm):
        tracker = mm.HawkesTracker(1.0, 0.5, 10.0)
        tracker.update(5_000, True)
        assert tracker.last_ts == 5_000
        assert tracker.intensity == 1.0

    def test_event_jumps_by_alpha_then_decays_towards_mu(self, mm):
        tracker = mm.HawkesTracker(1.0, 0.5, 10.0)
        tracker.update(1_000_000_000, False)
        tracker.update(1_100_000_000, True)
        assert tracker.intensity == pytest.approx(1.5)
        tracker.update(1_200_000_000, False)
        assert tracker.intensity == pytest.approx(1.0 + 0.5 * math.exp(-1.0))
        assert tracker.last_ts == 1_200_000_000

    @pytest.mark.parametrize("later_ts", [2_000_000_000, 1_000_000_000])
    def test_non_advancing_time_changes_nothing(self, mm, later_ts):
        tracker = mm.HawkesTracker(1.0, 0.5, 10.0)
        tracker.update(2_000_000_000, False)
        tracker.update(later_ts, True)
        assert tracker.intensity == 1.0
        assert tracker.last_ts == 2_000_000_000


class TestPropagatorTracker:
    def test_event_is_weighted_across_components(self, mm):
        tracker = mm.PropagatorTracker()
        tracker.add_event(-1.0, 3.0)
        impact = -math.log(4.0)
        assert list(tracker.components) == pytest.approx([0.5 * impact, 0.3 * impact, 0.2 * impact])
        assert tracker.total_impact == pytest.approx(impact)

    def test_update_decays_each_component_at_its_own_rate(self, mm):
        tracker = mm.PropagatorTracker()
        tracker.update(1_000_000_000)
        tracker.add_event(1.0, math.e - 1.0)
        tracker.update(1_010_000_000)
        expected = [w * math.exp(-b * 0.01) for w, b in zip([0.5, 0.3, 0.2], [100.0, 10.0, 1.0], strict=True)]
        assert list(tracker.components) == pytest.approx(expected)
        assert tracker.total_impact == pytest.approx(sum(expected))
        assert tracker.last_ts == 1_010_000_000

    @pytest.mark.parametrize("later_ts", [1_000_000_000, 500_000_000])
    def test_non_advancing_time_does_not_decay(self, mm, later_ts):
        tracker = mm.PropagatorTracker()
        tracker.update(1_000_000_000)
        tracker.add_event(1.0, 1.0)
        before = list(tracker.components)
        tracker.update(later_ts)
        assert list(tracker.components) == before
        assert tracker.last_ts == 1_000_000_000


class TestQuotingLoop:
    def test_returns_true_and_places_nothing_without_a_two_sided_book(self, mm):
        for book in (depth(best_bid=0.0), depth(best_ask=0.0)):
            hbt = FakeHbt(ticks=3, depth=book)
            assert mm.strategy(hbt) is True
            assert hbt.actions == []

    def test_first_tick_quotes_both_sides_around_the_mid_with_the_base_spread(self, mm):
        hbt = FakeHbt(ticks=1, depth=depth())
        mm.strategy(hbt)
        assert orders(hbt) == [
            ("buy", 1, 99.0, 1.0, mm.GTX, mm.LIMIT, False),
            ("sell", 2, 102.0, 1.0, mm.GTX, mm.LIMIT, False),
        ]
        assert ("clear_inactive", 0) in hbt.actions

    def test_quotes_are_held_until_the_requote_interval_then_replaced(self, mm):
        hbt = FakeHbt(ticks=3, depth=depth(), step_ns=60_000_000)
        mm.strategy(hbt)
        assert orders(hbt) == [
            ("buy", 1, 99.0, 1.0, mm.GTX, mm.LIMIT, False),
            ("sell", 2, 102.0, 1.0, mm.GTX, mm.LIMIT, False),
            ("cancel", 0, 1, False),
            ("cancel", 0, 2, False),
            ("buy", 3, 99.0, 1.0, mm.GTX, mm.LIMIT, False),
            ("sell", 4, 102.0, 1.0, mm.GTX, mm.LIMIT, False),
        ]

    def test_quote_within_the_interval_is_not_replaced(self, mm):
        hbt = FakeHbt(ticks=3, depth=depth(), step_ns=10_000_000)
        mm.strategy(hbt)
        assert [a[0] for a in orders(hbt)] == ["buy", "sell"]

    def test_buy_flow_skews_the_reservation_price_up(self, mm):
        trade = SimpleNamespace(ival=1, qty=math.e**2 - 1.0)
        hbt = FakeHbt(ticks=1, depth=depth(), trades_by_tick={1: [trade]})
        mm.strategy(hbt)
        assert orders(hbt) == [
            ("buy", 1, 100.0, 1.0, mm.GTX, mm.LIMIT, False),
            ("sell", 2, 103.0, 1.0, mm.GTX, mm.LIMIT, False),
        ]
        assert ("clear_trades", 0) in hbt.actions

    def test_sell_flow_skews_the_reservation_price_down(self, mm):
        trade = SimpleNamespace(ival=-1, qty=math.e**2 - 1.0)
        hbt = FakeHbt(ticks=1, depth=depth(), trades_by_tick={1: [trade]})
        mm.strategy(hbt)
        assert orders(hbt) == [
            ("buy", 1, 98.0, 1.0, mm.GTX, mm.LIMIT, False),
            ("sell", 2, 101.0, 1.0, mm.GTX, mm.LIMIT, False),
        ]
