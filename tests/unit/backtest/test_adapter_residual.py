from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from hft_platform.backtest import adapter as hbt_adapter
from hft_platform.backtest.risk_evaluator import BacktestRiskConfig
from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.strategy.base import BaseStrategy

_BUILDER_METHODS = (
    "intp_order_latency",
    "constant_order_latency",
    "risk_adverse_queue_model",
    "log_prob_queue_model",
    "l3_fifo_queue_model",
    "power_prob_queue_model",
    "tick_size",
    "lot_size",
    "trading_value_fee_model",
    "partial_fill_exchange",
    "no_partial_fill_exchange",
    "int_order_id_converter",
)


class _Builder:
    def __init__(self):
        self.calls = []
        for name in _BUILDER_METHODS:
            setattr(self, name, self._recorder(name))

    def _recorder(self, name):
        def record(*args):
            self.calls.append((name, args))
            return self

        return record

    def data(self, *args):
        self.calls.append(("data", args))
        return self

    def linear_asset(self, *args):
        return self

    def named(self, name):
        return [args for call, args in self.calls if call == name]


class _Hbt:
    def __init__(self):
        self.current_timestamp = 0
        self.depth_value = SimpleNamespace(best_bid=100.0, best_ask=100.5)
        self.status = 1
        self.wait_calls = []
        self.orders = []
        self.cancels = []

    def depth(self, asset):
        return self.depth_value

    def wait_next_feed(self, include_order_resp, timeout):
        self.wait_calls.append((include_order_resp, timeout))
        return self.status

    def submit_buy_order(self, *args):
        self.orders.append(("buy", args))

    def submit_sell_order(self, *args):
        self.orders.append(("sell", args))

    def cancel(self, *args):
        self.cancels.append(args)


class _Strategy(BaseStrategy):
    def on_stats(self, event):
        return None


@pytest.fixture
def build(monkeypatch):
    state = SimpleNamespace(builder=None, hbt=None)

    def factory(**kwargs):
        builder = _Builder()
        hbt = _Hbt()
        monkeypatch.setattr(hbt_adapter, "HFTBACKTEST_AVAILABLE", True, raising=False)
        monkeypatch.setattr(hbt_adapter, "BacktestAsset", lambda: builder, raising=False)
        monkeypatch.setattr(hbt_adapter, "HashMapMarketDepthBacktest", lambda assets: hbt, raising=False)
        monkeypatch.setattr(hbt_adapter, "GTC", "GTC", raising=False)
        monkeypatch.setattr(hbt_adapter, "IOC", "IOC", raising=False)
        monkeypatch.setattr(hbt_adapter, "LIMIT", "LIMIT", raising=False)
        wait_mode = kwargs.pop("wait_mode", "modern")
        monkeypatch.setattr(hbt_adapter, "detect_wait_status_mode", lambda: wait_mode)
        adapter = hbt_adapter.HftBacktestAdapter(
            strategy=_Strategy("s1"),
            asset_symbol=kwargs.pop("asset_symbol", "TMFA6"),
            data=kwargs.pop("data", "dummy"),
            tick_size=kwargs.pop("tick_size", 1.0),
            **kwargs,
        )
        state.builder, state.hbt = builder, hbt
        return adapter, builder, hbt

    return factory


def test_an_adapter_without_the_sdk_refuses_to_build(monkeypatch):
    monkeypatch.setattr(hbt_adapter, "HFTBACKTEST_AVAILABLE", False)

    with pytest.raises(ImportError, match="hftbacktest not installed"):
        hbt_adapter.HftBacktestAdapter(strategy=_Strategy("s1"), asset_symbol="TMFA6", data="x")


def test_the_module_reports_the_sdk_as_unavailable_when_its_import_fails(monkeypatch):
    monkeypatch.setitem(sys.modules, "hftbacktest", None)
    monkeypatch.setitem(sys.modules, "hftbacktest.order", None)
    spec = importlib.util.spec_from_file_location("hbt_adapter_without_sdk", Path(hbt_adapter.__file__))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module.HFTBACKTEST_AVAILABLE is False
    assert hbt_adapter.HFTBACKTEST_AVAILABLE is True


def test_an_unknown_tick_mode_is_rejected(build):
    with pytest.raises(ValueError, match="tick_mode must be 'feed' or 'elapse'"):
        build(tick_mode="sideways")


def test_risk_checks_are_wired_to_the_adapters_own_positions_only_when_enabled(build, monkeypatch):
    seen = {}

    class _Evaluator:
        def __init__(self, config, position_provider, price_scale_provider):
            seen.update(config=config, provider=position_provider, scale=price_scale_provider)

    monkeypatch.setattr(hbt_adapter, "BacktestRiskEvaluator", _Evaluator)
    config = BacktestRiskConfig(enabled=True)

    adapter, _, _ = build(risk_config=config)
    adapter.positions["TMFA6"] = 4

    assert isinstance(adapter._risk_evaluator, _Evaluator)
    assert seen["config"] is config
    assert seen["provider"]("TMFA6", "s1") == 4
    assert seen["provider"]("OTHER", "s1") == 0
    assert seen["scale"] is None

    disabled, _, _ = build(risk_config=BacktestRiskConfig(enabled=False))
    assert disabled._risk_evaluator is None
    assert build()[0]._risk_evaluator is None


def test_a_lob_engine_that_rejects_the_feature_engine_link_does_not_stop_the_build(build, monkeypatch):
    class _Engine:
        def __setattr__(self, name, value):
            raise AttributeError(name)

        def get_l1_scaled(self, symbol):
            return ("l1", symbol)

    monkeypatch.setattr(hbt_adapter, "LOBEngine", _Engine)

    adapter, _, _ = build(feature_mode="lob_feature")

    assert adapter.feature_mode == "lob_feature"
    assert isinstance(adapter._lob_engine, _Engine)
    assert adapter.ctx.get_l1_scaled("TMFA6") == ("l1", "TMFA6")


def test_a_lob_feature_run_links_the_engines_and_reads_features_from_the_feature_engine(build):
    adapter, _, _ = build(feature_mode="lob_feature")

    assert adapter._lob_engine.feature_engine is adapter._feature_engine
    assert adapter.ctx._feature_tuple_get == adapter._feature_engine.get_feature_tuple


def test_an_interpolated_latency_file_replaces_the_constant_latency(build):
    adapter, builder, _ = build(latency_model="IntpOrderLatency", latency_data_path="lat.npz")

    assert builder.named("intp_order_latency") == [("lat.npz",)]
    assert builder.named("constant_order_latency") == []


def test_an_interpolated_latency_without_a_file_falls_back_to_the_constant_latency(build):
    adapter, builder, _ = build(latency_model="IntpOrderLatency", latency_data_path=None, latency_us=250)

    assert builder.named("intp_order_latency") == []
    assert builder.named("constant_order_latency") == [(250_000, 250_000)]


@pytest.mark.parametrize(
    ("queue_model", "method", "args"),
    [
        ("RiskAdverseQueueModel", "risk_adverse_queue_model", ()),
        ("risk_adverse", "risk_adverse_queue_model", ()),
        ("LogProbQueueModel", "log_prob_queue_model", ()),
        ("L3FIFOQueueModel", "l3_fifo_queue_model", ()),
        ("PowerProbQueueModel(2.5)", "power_prob_queue_model", (2.5,)),
        ("SomethingElse", "power_prob_queue_model", (3.0,)),
    ],
)
def test_the_queue_model_name_selects_the_builder_call(build, queue_model, method, args):
    adapter, builder, _ = build(queue_model=queue_model)

    assert builder.named(method) == [args]
    assert adapter.queue_model == queue_model
    assert adapter.calibration_profile_id == "uncalibrated"
    other = [name for name in _BUILDER_METHODS if name.endswith("queue_model") and name != method]
    assert all(builder.named(name) == [] for name in other)


@pytest.mark.parametrize(
    ("maker", "taker", "expected"),
    [(0.0, 0.0, []), (0.0001, 0.0, [(0.0001, 0.0)]), (0.0, 0.0002, [(0.0, 0.0002)])],
)
def test_a_fee_model_is_configured_only_when_a_fee_is_given(build, maker, taker, expected):
    _, builder, _ = build(maker_fee=maker, taker_fee=taker)

    assert builder.named("trading_value_fee_model") == expected


@pytest.mark.parametrize(
    ("exchange_model", "partial_fill", "partial"),
    [
        ("PartialFillExchange", False, True),
        ("NoPartialFillExchange", True, False),
        ("NoPartialFillExchange", False, False),
        ("Anything", True, True),
        ("Anything", False, False),
    ],
)
def test_the_exchange_model_and_partial_fill_flag_choose_the_fill_semantics(
    build, exchange_model, partial_fill, partial
):
    _, builder, _ = build(exchange_model=exchange_model, partial_fill=partial_fill)

    assert (builder.named("partial_fill_exchange") == [()]) is partial
    assert (builder.named("no_partial_fill_exchange") == [()]) is (not partial)


def test_a_feature_array_source_drives_the_strategys_feature_tuples(build):
    timestamps = np.array([10, 20, 30], dtype=np.int64)
    features = np.array([[1.0, 2.0], [3.0, 4.0], [5.0, 6.0]])

    adapter, _, hbt = build(feature_array_source=(timestamps, features))

    lookup = adapter.ctx.get_feature_tuple
    hbt.current_timestamp = 5
    assert lookup("TMFA6") == (1.0, 2.0)
    hbt.current_timestamp = 25
    assert lookup("TMFA6") == (3.0, 4.0)
    hbt.current_timestamp = 99
    assert lookup("TMFA6") == (5.0, 6.0)
    hbt.current_timestamp = 0
    assert lookup("TMFA6") == (5.0, 6.0)


@pytest.mark.parametrize(
    ("tick_mode", "expected"),
    [("elapse", "elapse-result"), ("feed", "feed-result"), (" ELAPSE ", "elapse-result")],
)
def test_the_tick_mode_selects_which_run_loop_executes(build, monkeypatch, tick_mode, expected):
    adapter, _, _ = build(tick_mode=tick_mode)
    monkeypatch.setattr(hbt_adapter, "run_elapse", lambda a: ("elapse-result", a))
    monkeypatch.setattr(hbt_adapter, "run_feed", lambda a: ("feed-result", a))

    assert adapter.run() == (expected, adapter)


def test_fill_stats_use_the_equity_span_when_there_are_fewer_than_two_fills(build):
    adapter, _, _ = build()
    adapter._total_buy_fills = 2
    adapter._equity_ts_buf[:2] = [0, 3_600_000_000_000]
    adapter._equity_count = 2

    stats = adapter.fill_stats

    assert stats["fill_rate_per_hour"] == pytest.approx(2.0)
    assert stats["n_fill_events"] == 0
    assert stats["adverse_selection_mean"] == 0.0


def test_fill_stats_without_any_time_span_report_a_zero_rate(build):
    adapter, _, _ = build()
    adapter._total_sell_fills = 4

    assert adapter.fill_stats["fill_rate_per_hour"] == 0.0
    assert adapter.fill_stats["total_fills"] == 4


def test_the_mid_price_is_the_float_midpoint_or_nan_for_an_empty_side(build):
    adapter, _, hbt = build()
    assert adapter.get_mid_price() == pytest.approx(100.25)

    hbt.depth_value = SimpleNamespace(best_bid=0, best_ask=100.5)
    assert np.isnan(adapter.get_mid_price())

    hbt.depth_value = SimpleNamespace(best_bid=100.0, best_ask=2147483647)
    assert np.isnan(adapter.get_mid_price())


def test_the_scaled_mid_is_an_integer_sum_of_the_scaled_sides_and_the_spread_is_in_price_units(build):
    adapter, _, hbt = build(price_scale=10_000)
    hbt.depth_value = SimpleNamespace(best_bid=100.0, best_ask=100.5)

    assert adapter.get_mid_price_x2() == 1_000_000 + 1_005_000
    assert adapter.get_spread() == pytest.approx(0.5)


@pytest.mark.parametrize(
    ("mode", "status", "timeout", "expected"),
    [
        ("modern", 1, 0, False),
        ("modern", 2, 0, True),
        ("modern", 3, 0, True),
        ("legacy", 1, 0, False),
        ("legacy", 0, 0, True),
    ],
)
def test_wait_status_codes_mean_continue_or_stop_depending_on_the_sdk_generation(
    build, mode, status, timeout, expected
):
    adapter, _, hbt = build(wait_mode=mode, timeout=timeout)
    hbt.status = status

    assert adapter._wait_for_next_feed() is expected


def test_the_wait_uses_a_huge_default_timeout_on_modern_sdks_and_minus_one_on_legacy_ones(build):
    modern, _, modern_hbt = build(wait_mode="modern")
    modern._wait_for_next_feed()
    legacy, _, legacy_hbt = build(wait_mode="legacy")
    legacy.status = 1
    legacy._wait_for_next_feed()
    explicit, _, explicit_hbt = build(wait_mode="modern", timeout=500)
    explicit._wait_for_next_feed()

    assert modern_hbt.wait_calls == [(True, 10**18)]
    assert legacy_hbt.wait_calls == [(True, -1)]
    assert explicit_hbt.wait_calls == [(True, 500)]


@pytest.mark.parametrize(
    ("mode", "status", "error", "message"),
    [
        ("modern", 0, TimeoutError, "timed out"),
        ("modern", 7, RuntimeError, "Unexpected hftbacktest wait_next_feed status: 7"),
        ("legacy", 5, RuntimeError, "Unexpected legacy hftbacktest wait_next_feed status: 5"),
    ],
)
def test_unexpected_wait_statuses_fail_loudly(build, mode, status, error, message):
    adapter, _, hbt = build(wait_mode=mode)
    hbt.status = status

    with pytest.raises(error, match=message):
        adapter._wait_for_next_feed()


def _intent(side=Side.BUY, intent_type=IntentType.NEW, tif=TIF.LIMIT, target=None):
    return OrderIntent(
        intent_id=11,
        strategy_id="s1",
        symbol="TMFA6",
        intent_type=intent_type,
        side=side,
        price=1_005_000,
        qty=2,
        tif=tif,
        target_order_id=target,
    )


@pytest.mark.parametrize(
    ("side", "tif", "venue_side", "venue_tif"),
    [
        (Side.BUY, TIF.LIMIT, "buy", "GTC"),
        (Side.SELL, TIF.LIMIT, "sell", "GTC"),
        (Side.SELL, TIF.IOC, "sell", "IOC"),
    ],
)
def test_new_orders_go_out_descaled_with_the_matching_side_and_time_in_force(build, side, tif, venue_side, venue_tif):
    adapter, _, hbt = build()

    adapter.execute_intent(_intent(side=side, tif=tif))

    assert hbt.orders == [(venue_side, (0, 11, pytest.approx(100.5), 2, venue_tif, "LIMIT", False))]


def test_a_cancel_is_sent_only_when_it_names_the_order_to_cancel(build):
    adapter, _, hbt = build()

    adapter.execute_intent(_intent(intent_type=IntentType.CANCEL, target="42"))
    adapter.execute_intent(_intent(intent_type=IntentType.CANCEL, target=None))

    assert hbt.cancels == [(0, 42, False)]
    assert hbt.orders == []


def test_scaling_a_price_uses_the_adapters_fixed_scale(build):
    adapter, _, _ = build(price_scale=10_000)

    assert adapter._scale_price("TMFA6", 100.5) == 1_005_000


class _Balances:
    def __init__(self, **methods):
        for name, fn in methods.items():
            setattr(self, name, fn)


def test_the_balance_is_read_from_the_first_source_that_yields_a_number(build):
    adapter, _, hbt = build(initial_balance=5.0)

    def broken(asset):
        raise RuntimeError("down")

    def no_arg():
        return 7

    hbt.balance = broken
    hbt.cash = no_arg
    hbt.asset_balance = lambda asset: 99.0

    assert adapter._read_balance(0) == 7.0
    assert adapter._last_known_balance == 7.0


def test_a_balance_source_failing_even_without_arguments_is_skipped(build):
    adapter, _, hbt = build(initial_balance=5.0)

    def picky(*args):
        if args:
            raise TypeError("no args please")
        raise RuntimeError("still down")

    hbt.balance = picky
    hbt.asset_balance = lambda asset: 12.5

    assert adapter._read_balance(0) == 12.5


def test_the_last_known_balance_is_kept_when_no_source_answers_with_a_number(build):
    adapter, _, hbt = build(initial_balance=5.0)
    hbt.balance = lambda asset: "n/a"

    assert adapter._read_balance(0) == 5.0


def test_equity_samples_are_exposed_as_plain_lists_and_arrays(build):
    adapter, _, hbt = build(initial_balance=1000.0, equity_sample_ns=10)
    hbt.balance = lambda asset: 1000.0
    adapter.positions["TMFA6"] = 2

    adapter._maybe_record_equity_point(100, 1_000_000, 1_010_000)

    assert adapter._equity_timestamps_ns == [100]
    assert adapter._equity_values == [pytest.approx(1000.0 + 2 * 2_010_000 / 2.0)]
    assert adapter.equity_timestamps_ns.tolist() == [100]
    assert adapter.equity_values.tolist() == [pytest.approx(1000.0 + 2 * 2_010_000 / 2.0)]
