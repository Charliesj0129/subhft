"""Behaviour of the numba alpha strategies, executed as plain Python so the numeric logic is measured."""

from __future__ import annotations

import math
import types

import numpy as np
import pytest

from hft_platform.strategies.alpha import alpha_deep_hawkes, alpha_hawkes, alpha_mhp, alpha_ofi, alpha_propagator
from tests.unit.strategies.interpreted import load_interpreted


@pytest.fixture(scope="module")
def hawkes():
    return load_interpreted(alpha_hawkes, "alpha_hawkes_interpreted")


@pytest.fixture(scope="module")
def deep():
    return load_interpreted(alpha_deep_hawkes, "alpha_deep_hawkes_interpreted")


@pytest.fixture(scope="module")
def mhp():
    return load_interpreted(alpha_mhp, "alpha_mhp_interpreted")


@pytest.fixture(scope="module")
def ofi():
    return load_interpreted(alpha_ofi, "alpha_ofi_interpreted")


@pytest.fixture(scope="module")
def propagator():
    return load_interpreted(alpha_propagator, "alpha_propagator_interpreted")


class FakeHbt:
    """Backtest handle that ends the loop after a fixed number of ticks."""

    def __init__(self, ticks, trades_by_tick=None, start_ts=1_000_000_000, step_ns=1_000_000):
        self.ticks = ticks
        self.count = 0
        self.current_timestamp = start_ts
        self.step_ns = step_ns
        self.trades_by_tick = trades_by_tick or {}
        self.cleared = []
        self.elapsed = []

    def elapse(self, ns):
        self.elapsed.append(ns)
        if self.count >= self.ticks:
            return 1
        self.count += 1
        self.current_timestamp += self.step_ns
        return 0

    def last_trades(self, asset_no):
        return self.trades_by_tick.get((self.count, asset_no), [])

    def clear_last_trades(self, asset_no):
        self.cleared.append((self.count, asset_no))


def trade(ival, qty):
    return types.SimpleNamespace(ival=ival, qty=qty)


class TestHawkesTracker:
    def test_starts_at_base_intensity(self, hawkes):
        tracker = hawkes.HawkesTracker(1.0, 0.5, 10.0)
        assert (tracker.mu, tracker.alpha, tracker.beta) == (1.0, 0.5, 10.0)
        assert tracker.intensity == 1.0
        assert tracker.last_ts == 0

    def test_first_update_only_records_timestamp(self, hawkes):
        tracker = hawkes.HawkesTracker(1.0, 0.5, 10.0)
        tracker.update(5_000, True)
        assert tracker.last_ts == 5_000
        assert tracker.intensity == 1.0

    def test_event_adds_alpha_and_later_tick_decays_towards_mu(self, hawkes):
        tracker = hawkes.HawkesTracker(1.0, 0.5, 10.0)
        tracker.update(1_000_000_000, False)
        tracker.update(1_100_000_000, True)
        assert tracker.intensity == pytest.approx(1.5)
        tracker.update(1_200_000_000, False)
        assert tracker.intensity == pytest.approx(1.0 + 0.5 * math.exp(-10.0 * 0.1))
        assert tracker.last_ts == 1_200_000_000

    def test_backwards_timestamp_applies_no_decay(self, hawkes):
        tracker = hawkes.HawkesTracker(1.0, 0.5, 10.0)
        tracker.update(2_000_000_000, False)
        tracker.update(2_100_000_000, True)
        before = tracker.intensity
        tracker.update(1_000_000_000, False)
        assert tracker.intensity == pytest.approx(before)
        assert tracker.last_ts == 1_000_000_000


class TestHawkesStrategy:
    def test_returns_true_when_the_loop_ends(self, hawkes):
        hbt = FakeHbt(ticks=3, trades_by_tick={(1, 0): [object()]})
        assert hawkes.hawkes_strategy(hbt) is True
        assert hbt.elapsed == [1_000_000] * 4
        assert hbt.cleared == [(1, 0), (2, 0), (3, 0)]

    def test_trades_drive_the_tracker(self, hawkes, monkeypatch):
        seen = []

        class Spy:
            def __init__(self, mu, alpha, beta):
                self.args = (mu, alpha, beta)
                self.intensity = 6.0

            def update(self, ts, is_event):
                seen.append((ts, is_event))

        monkeypatch.setattr(hawkes, "HawkesTracker", Spy)
        hbt = FakeHbt(ticks=2, trades_by_tick={(1, 0): [object()]})
        assert hawkes.hawkes_strategy(hbt) is True
        assert seen == [(1_001_000_000, True), (1_002_000_000, False)]

    def test_strategy_alias_is_the_hawkes_strategy(self, hawkes):
        assert hawkes.strategy is hawkes.hawkes_strategy


class TestDeepHawkes:
    def test_weights_have_lstm_shapes_and_zero_state(self, deep):
        np.random.seed(7)
        tracker = deep.LSTMTracker()
        assert tracker.W.shape == (4 * deep.HIDDEN_DIM, deep.INPUT_DIM + deep.HIDDEN_DIM)
        assert tracker.W_out.shape == (deep.HIDDEN_DIM,)
        assert not tracker.h.any() and not tracker.c.any() and not tracker.b.any()
        assert np.abs(tracker.W).max() <= 0.1
        assert tracker.intensity == 0.0 and tracker.last_ts == 0

    @pytest.mark.parametrize(
        ("x", "sigmoid", "tanh", "softplus"),
        [(0.0, 0.5, 0.0, math.log(2.0)), (2.0, 1 / (1 + math.exp(-2.0)), math.tanh(2.0), math.log(1 + math.exp(2.0)))],
    )
    def test_activations(self, deep, x, sigmoid, tanh, softplus):
        tracker = deep.LSTMTracker()
        assert tracker.sigmoid(x) == pytest.approx(sigmoid)
        assert tracker.tanh_activation(x) == pytest.approx(tanh)
        assert tracker.softplus(x) == pytest.approx(softplus)

    def test_update_records_only_the_first_timestamp(self, deep):
        tracker = deep.LSTMTracker()
        tracker.update(10)
        tracker.update(99)
        assert tracker.last_ts == 10

    def test_step_computes_the_gate_equations(self, deep):
        tracker = deep.LSTMTracker()
        hidden = deep.HIDDEN_DIM
        tracker.W = np.zeros_like(tracker.W)
        tracker.W_out = np.zeros(hidden)
        tracker.W[3 * hidden, 0] = 1.0
        tracker.W[3 * hidden, 2] = 2.0
        tracker.W_out[0] = 1.0
        tracker.b_out = 0.25
        tracker.last_ts = 1_000_000_000
        tracker.step(1.0, 5.0, 3_000_000_000)
        candidate = math.tanh(1.0 * 1.0 + 2.0 * 2.0)
        cell = 0.5 * candidate
        hidden_out = 0.5 * math.tanh(cell)
        assert tracker.c[0] == pytest.approx(cell)
        assert tracker.h[0] == pytest.approx(hidden_out)
        assert tracker.intensity == pytest.approx(math.log(1.0 + math.exp(0.25 + hidden_out)))
        assert tracker.last_ts == 3_000_000_000
        assert not tracker.h[1:].any()

    @pytest.mark.parametrize("intensity", [11.0, 1.0])
    def test_strategy_steps_once_per_trade_and_updates_each_tick(self, deep, monkeypatch, intensity):
        calls = []

        class Spy:
            def __init__(self):
                self.intensity = intensity

            def update(self, ts):
                calls.append(("update", ts))

            def step(self, sign, qty, ts):
                calls.append(("step", sign, qty, ts))

        monkeypatch.setattr(deep, "LSTMTracker", Spy)
        hbt = FakeHbt(ticks=2, trades_by_tick={(1, 0): [trade(1, 3), trade(-1, 4)]})
        assert deep.strategy(hbt) is True
        assert calls == [
            ("update", 1_001_000_000),
            ("step", 1.0, 3.0, 1_001_000_000),
            ("step", -1.0, 4.0, 1_001_000_000),
            ("update", 1_002_000_000),
        ]
        assert hbt.cleared == [(1, 0), (2, 0)]


class TestMhpTracker:
    @pytest.fixture
    def tracker(self, mhp):
        mu = np.array([1.0, 2.0])
        alpha = np.array([[0.5, 0.1], [0.8, 0.5]])
        beta = np.array([10.0, 20.0])
        return mhp.MHPTracker(mu, alpha, beta)

    def test_intensities_start_at_mu_and_do_not_alias_it(self, tracker):
        assert list(tracker.intensities) == [1.0, 2.0]
        tracker.intensities[0] = 9.0
        assert tracker.mu[0] == 1.0

    def test_first_decay_call_only_records_timestamp(self, tracker):
        tracker.update_decay(1, 7_000)
        assert tracker.last_ts[1] == 7_000 and tracker.last_ts[0] == 0
        assert tracker.intensities[1] == 2.0

    def test_decay_pulls_intensity_to_mu_for_its_own_dimension(self, tracker):
        tracker.update_decay(0, 1_000_000_000)
        tracker.trigger_excitation(0)
        tracker.update_decay(0, 1_100_000_000)
        assert tracker.intensities[0] == pytest.approx(1.0 + 0.5 * math.exp(-10.0 * 0.1))
        assert tracker.last_ts[0] == 1_100_000_000
        assert tracker.intensities[1] == pytest.approx(2.0 + 0.8)

    def test_non_advancing_time_leaves_state_alone(self, tracker):
        tracker.update_decay(0, 2_000_000_000)
        tracker.trigger_excitation(1)
        before = tracker.intensities.copy()
        tracker.update_decay(0, 2_000_000_000)
        tracker.update_decay(0, 1_000_000_000)
        assert list(tracker.intensities) == list(before)
        assert tracker.last_ts[0] == 2_000_000_000

    def test_excitation_adds_the_source_column(self, tracker):
        tracker.trigger_excitation(1)
        assert list(tracker.intensities) == pytest.approx([1.1, 2.5])


class TestMhpStrategy:
    def test_only_assets_with_trades_excite_and_clear(self, mhp, monkeypatch):
        events = []

        class Spy:
            def __init__(self, mu, alpha, beta):
                events.append(("init", list(mu), alpha.tolist(), list(beta)))

            def update_decay(self, idx, ts):
                events.append(("decay", idx, ts))

            def trigger_excitation(self, idx):
                events.append(("excite", idx))

        monkeypatch.setattr(mhp, "MHPTracker", Spy)
        hbt = FakeHbt(ticks=1, trades_by_tick={(1, 1): [object()]})
        assert mhp.mhp_strategy(hbt) is True
        assert events[0] == ("init", [1.0, 1.0], [[0.5, 0.1], [0.8, 0.5]], [10.0, 10.0])
        assert events[1:] == [("decay", 0, 1_001_000_000), ("decay", 1, 1_001_000_000), ("excite", 1)]
        assert hbt.cleared == [(1, 1)]

    def test_alias(self, mhp):
        assert mhp.strategy is mhp.mhp_strategy


class TestAlphaOfi:
    def test_first_update_only_seeds_previous_quote(self, ofi):
        alpha = ofi.AlphaOFI()
        alpha.update(100.0, 101.0, 5.0, 7.0)
        assert (alpha.prev_bid_p, alpha.prev_ask_p, alpha.prev_bid_v, alpha.prev_ask_v) == (100.0, 101.0, 5.0, 7.0)
        assert alpha.ofi == 0.0 and alpha.obi == 0.0

    @pytest.mark.parametrize(
        ("bid_p", "ask_p", "bid_v", "ask_v", "expected_ofi"),
        [
            (101.0, 101.0, 6.0, 9.0, 6.0 - (9.0 - 7.0)),
            (99.0, 101.0, 6.0, 9.0, -5.0 - (9.0 - 7.0)),
            (100.0, 101.0, 8.0, 9.0, (8.0 - 5.0) - (9.0 - 7.0)),
            (100.0, 100.0, 5.0, 4.0, 5.0 - 5.0 - 4.0),
            (100.0, 102.0, 5.0, 4.0, 5.0 - 5.0 + 7.0),
        ],
    )
    def test_order_flow_imbalance_cases(self, ofi, bid_p, ask_p, bid_v, ask_v, expected_ofi):
        alpha = ofi.AlphaOFI()
        alpha.update(100.0, 101.0, 5.0, 7.0)
        alpha.update(bid_p, ask_p, bid_v, ask_v)
        assert alpha.ofi == pytest.approx(expected_ofi)
        assert alpha.obi == pytest.approx((bid_v - ask_v) / (bid_v + ask_v))
        assert (alpha.prev_bid_p, alpha.prev_ask_p, alpha.prev_bid_v, alpha.prev_ask_v) == (bid_p, ask_p, bid_v, ask_v)

    def test_empty_book_has_zero_imbalance(self, ofi):
        alpha = ofi.AlphaOFI()
        alpha.update(100.0, 101.0, 5.0, 7.0)
        alpha.obi = 0.9
        alpha.update(100.0, 101.0, 0.0, 0.0)
        assert alpha.obi == 0.0


class TestOfiStrategy:
    def test_skips_empty_sides_and_feeds_the_rest(self, ofi, monkeypatch):
        fed = []

        class Spy:
            def update(self, bid, ask, bid_qty, ask_qty):
                fed.append((bid, ask, bid_qty, ask_qty))

        depths = [
            types.SimpleNamespace(best_bid=0.0, best_ask=101.0, best_bid_qty=1.0, best_ask_qty=1.0),
            types.SimpleNamespace(best_bid=100.0, best_ask=0.0, best_bid_qty=1.0, best_ask_qty=1.0),
            types.SimpleNamespace(best_bid=100.0, best_ask=101.0, best_bid_qty=3.0, best_ask_qty=4.0),
        ]

        class Hbt:
            def __init__(self):
                self.count = 0
                self.cleared = []

            def elapse(self, ns):
                assert ns == 100_000
                self.count += 1
                return 0 if self.count <= 3 else 1

            def clear_inactive_orders(self, asset_no):
                self.cleared.append(asset_no)

            def depth(self, asset_no):
                return depths[self.count - 1]

        monkeypatch.setattr(ofi, "AlphaOFI", Spy)
        hbt = Hbt()
        assert ofi.ofi_strategy(hbt) is True
        assert fed == [(100.0, 101.0, 3.0, 4.0)]
        assert hbt.cleared == [0, 0, 0]

    def test_alias(self, ofi):
        assert ofi.strategy is ofi.ofi_strategy


class TestPropagator:
    def test_event_spreads_impact_across_weighted_components(self, propagator):
        tracker = propagator.PropagatorTracker()
        tracker.add_event(1.0, 3.0)
        magnitude = math.log(4.0)
        assert list(tracker.components) == pytest.approx([0.5 * magnitude, 0.3 * magnitude, 0.2 * magnitude])
        assert tracker.total_impact == pytest.approx(magnitude)

    def test_sell_event_is_negative(self, propagator):
        tracker = propagator.PropagatorTracker()
        tracker.add_event(-1.0, 0.0)
        assert tracker.total_impact == 0.0
        tracker.add_event(-1.0, 1.0)
        assert tracker.total_impact == pytest.approx(-math.log(2.0))

    def test_update_decays_each_component_at_its_own_rate(self, propagator):
        tracker = propagator.PropagatorTracker()
        tracker.update(1_000_000_000)
        assert tracker.last_ts == 1_000_000_000
        tracker.add_event(1.0, math.e - 1.0)
        tracker.update(1_010_000_000)
        expected = [w * math.exp(-b * 0.01) for w, b in zip([0.5, 0.3, 0.2], [100.0, 10.0, 1.0], strict=True)]
        assert list(tracker.components) == pytest.approx(expected)
        assert tracker.total_impact == pytest.approx(sum(expected))
        assert tracker.last_ts == 1_010_000_000

    def test_update_ignores_non_advancing_time(self, propagator):
        tracker = propagator.PropagatorTracker()
        tracker.update(2_000_000_000)
        tracker.add_event(1.0, 1.0)
        before = tracker.components.copy()
        tracker.update(2_000_000_000)
        tracker.update(1_000_000_000)
        assert list(tracker.components) == list(before)
        assert tracker.last_ts == 2_000_000_000

    def test_strategy_feeds_signed_trades_to_the_tracker(self, propagator, monkeypatch):
        calls = []

        class Spy:
            def update(self, ts):
                calls.append(("update", ts))

            def add_event(self, sign, qty):
                calls.append(("event", sign, qty))

        monkeypatch.setattr(propagator, "PropagatorTracker", Spy)
        hbt = FakeHbt(ticks=1, trades_by_tick={(1, 0): [trade(-1, 2), trade(1, 5)]})
        assert propagator.strategy(hbt) is True
        assert calls == [("update", 1_001_000_000), ("event", -1.0, 2.0), ("event", 1.0, 5.0)]
        assert hbt.cleared == [(1, 0)]
