from __future__ import annotations

from importlib import metadata as importlib_metadata
from types import SimpleNamespace

import numpy as np
import pytest

from hft_platform.backtest import _hbt_utils as utils
from hft_platform.events import LOBStatsEvent


def _stats(ts: int = 7) -> LOBStatsEvent:
    return LOBStatsEvent(
        symbol="TMFA6",
        ts=ts,
        imbalance=0.25,
        best_bid=1_000_000,
        best_ask=1_010_000,
        bid_depth=3,
        ask_depth=5,
    )


class _Adapter:
    def __init__(self, **kwargs):
        self.symbol = "TMFA6"
        self.feature_mode = "lob_feature"
        self._lob_engine = None
        self._feature_engine = None
        self.bidask_requests = []
        for key, value in kwargs.items():
            setattr(self, key, value)

    def _build_l1_bidask_event(self, dp, ts_ns):
        self.bidask_requests.append((dp, ts_ns))
        return ("bidask", ts_ns)


class _LobEngine:
    def __init__(self, result):
        self.result = result
        self.seen = []

    def process_event(self, event):
        self.seen.append(event)
        return self.result


@pytest.mark.parametrize(
    ("bid", "ask", "expected"),
    [
        (100.0, 101.0, True),
        (float("nan"), 101.0, False),
        (100.0, float("nan"), False),
        (0.0, 101.0, False),
        (100.0, 2147483647, False),
        (101.0, 101.0, False),
        (102.0, 101.0, False),
    ],
)
def test_depth_is_valid_only_for_a_positive_uncrossed_finite_book(bid, ask, expected):
    assert utils.validate_depth(bid, ask) is expected


def test_resolve_qty_takes_the_first_present_attribute_and_keeps_a_real_zero():
    assert utils.resolve_qty(SimpleNamespace(best_bid_qty=0, bid_qty=9), "best_bid_qty", "bid_qty") == 0
    assert utils.resolve_qty(SimpleNamespace(bid_qty="4"), "best_bid_qty", "bid_qty") == 4
    assert utils.resolve_qty(SimpleNamespace(), "best_bid_qty", "bid_qty") == 0


def test_call_if_exists_returns_the_call_result_or_the_object_itself():
    obj = SimpleNamespace(double=lambda x: x * 2, boom=lambda: 1 / 0, not_callable=3)

    assert utils.call_if_exists(obj, "double", 4) == 8
    assert utils.call_if_exists(obj, "missing") is obj
    assert utils.call_if_exists(obj, "not_callable") is obj
    assert utils.call_if_exists(obj, "boom") is obj


def test_without_a_lob_engine_the_event_is_built_from_the_raw_depth():
    adapter = _Adapter(feature_mode="basic")
    dp = SimpleNamespace(best_bid_qty=6, best_ask_qty=2)

    event, feature = utils.build_lob_event(adapter, dp, 55, 1_000_000, 1_010_000)

    assert feature is None
    assert (event.symbol, event.ts, event.best_bid, event.best_ask) == ("TMFA6", 55, 1_000_000, 1_010_000)
    assert (event.bid_depth, event.ask_depth) == (6, 2)
    assert event.imbalance == pytest.approx(0.5)
    assert adapter.bidask_requests == []


def test_an_empty_book_has_zero_imbalance():
    event, _ = utils.build_lob_event(_Adapter(feature_mode="basic"), SimpleNamespace(), 1, 1_000_000, 1_010_000)

    assert (event.bid_depth, event.ask_depth, event.imbalance) == (0, 0, 0.0)


def test_a_lob_engine_that_yields_no_stats_falls_back_to_the_raw_depth_event():
    engine = _LobEngine(result=None)
    adapter = _Adapter(_lob_engine=engine)
    dp = SimpleNamespace(bid_qty=1, ask_qty=3)

    event, feature = utils.build_lob_event(adapter, dp, 9, 1_000_000, 1_010_000)

    assert engine.seen == [("bidask", 9)]
    assert feature is None
    assert (event.bid_depth, event.ask_depth, event.ts) == (1, 3, 9)


def test_stats_from_the_lob_engine_are_used_as_is_without_a_feature_engine():
    stats = _stats()
    adapter = _Adapter(_lob_engine=_LobEngine(stats))

    event, feature = utils.build_lob_event(adapter, SimpleNamespace(), 9, 1, 2)

    assert event is stats
    assert feature is None


def test_a_feature_engine_with_a_book_update_hook_receives_the_bidask_and_stats():
    stats = _stats()
    calls = []

    def process_lob_update(bidask, got_stats, local_ts_ns):
        calls.append((bidask, got_stats, local_ts_ns))
        return "feature-from-update"

    adapter = _Adapter(
        _lob_engine=_LobEngine(stats),
        _feature_engine=SimpleNamespace(process_lob_update=process_lob_update),
    )

    event, feature = utils.build_lob_event(adapter, SimpleNamespace(), 12, 1, 2)

    assert (event, feature) == (stats, "feature-from-update")
    assert calls == [(("bidask", 12), stats, 12)]


def test_a_feature_engine_without_the_hook_is_fed_the_stats_instead():
    stats = _stats()
    calls = []

    class _Engine:
        def process_lob_stats(self, got_stats, local_ts_ns):
            calls.append((got_stats, local_ts_ns))
            return "feature-from-stats"

    adapter = _Adapter(_lob_engine=_LobEngine(stats), _feature_engine=_Engine())

    event, feature = utils.build_lob_event(adapter, SimpleNamespace(), 13, 1, 2)

    assert (event, feature) == (stats, "feature-from-stats")
    assert calls == [(stats, 13)]


class _FillAdapter:
    def __init__(self, prev, new):
        self._prev_position = prev
        self.new = new
        self.symbol = "TMFA6"
        self.positions = {}
        self._total_buy_fills = 0
        self._total_sell_fills = 0
        self.fills = []
        self.equity = []

    def _sync_positions(self):
        self.positions[self.symbol] = self.new

    def _record_fill(self, ts_ns, delta, new_pos, mid_x2):
        self.fills.append((ts_ns, delta, new_pos, mid_x2))

    def _maybe_record_equity_point(self, ts_ns, bid, ask):
        self.equity.append((ts_ns, bid, ask))


@pytest.mark.parametrize(
    ("prev", "new", "buys", "sells", "fills"),
    [
        (0, 3, 3, 0, [(50, 3, 3, 2_010_000)]),
        (2, -1, 0, 3, [(50, -3, -1, 2_010_000)]),
        (4, 4, 0, 0, []),
    ],
)
def test_a_position_change_is_booked_as_a_buy_or_sell_fill_at_the_integer_mid(prev, new, buys, sells, fills):
    adapter = _FillAdapter(prev, new)

    utils.process_fills(adapter, 50, 1_000_000, 1_010_000)

    assert (adapter._total_buy_fills, adapter._total_sell_fills) == (buys, sells)
    assert adapter.fills == fills
    assert adapter._prev_position == new
    assert adapter.equity == [(50, 1_000_000, 1_010_000)]


class _Strategy:
    def __init__(self, first, second=None):
        self.first = first
        self.second = second
        self.events = []

    def handle_event(self, ctx, event):
        self.events.append(event)
        return list(self.first if len(self.events) == 1 else (self.second or []))


class _DispatchAdapter:
    def __init__(self, strategy, dispatch_feature_events, risk=None):
        self.strategy = strategy
        self.ctx = object()
        self.dispatch_feature_events = dispatch_feature_events
        self.executed = []
        self.rejections = []
        if risk is not None:
            self._risk_evaluator = risk

    def execute_intent(self, intent):
        self.executed.append(intent)

    def _record_rejection(self, intent, reason):
        self.rejections.append((intent, reason))


def test_feature_events_are_dispatched_only_when_the_adapter_asks_for_them():
    strategy = _Strategy(["a"], ["b"])
    adapter = _DispatchAdapter(strategy, dispatch_feature_events=True)

    utils.dispatch_strategy(adapter, "lob", "feature")

    assert strategy.events == ["lob", "feature"]
    assert adapter.executed == ["a", "b"]

    muted = _DispatchAdapter(_Strategy(["a"], ["b"]), dispatch_feature_events=False)
    utils.dispatch_strategy(muted, "lob", "feature")
    assert muted.strategy.events == ["lob"]
    assert muted.executed == ["a"]


def test_a_feature_event_that_produces_nothing_adds_no_intents():
    strategy = _Strategy(["a"], [])
    adapter = _DispatchAdapter(strategy, dispatch_feature_events=True)

    utils.dispatch_strategy(adapter, "lob", "feature")

    assert adapter.executed == ["a"]


def test_the_risk_evaluator_filters_rejected_intents_and_records_why():
    class _Risk:
        def evaluate(self, intent):
            approved = intent != "bad"
            return SimpleNamespace(approved=approved, reason_code="" if approved else "MAX_POS")

    adapter = _DispatchAdapter(_Strategy(["ok", "bad"]), dispatch_feature_events=False, risk=_Risk())

    utils.dispatch_strategy(adapter, "lob", None)

    assert adapter.executed == ["ok"]
    assert adapter.rejections == [("bad", "MAX_POS")]


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("2.4.0", "modern"),
        ("2.10.1", "modern"),
        ("3.0", "modern"),
        ("2.3.9", "legacy"),
        ("1.9", "legacy"),
        ("2", "legacy"),
        ("3", "modern"),
        ("2.4rc1", "modern"),
        ("x.y", "legacy"),
    ],
)
def test_wait_status_mode_follows_the_installed_hftbacktest_version(monkeypatch, version, expected):
    monkeypatch.setattr(importlib_metadata, "version", lambda name: version)

    assert utils.detect_wait_status_mode() == expected


def test_wait_status_mode_is_legacy_when_the_version_cannot_be_read(monkeypatch):
    def missing(name):
        raise importlib_metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib_metadata, "version", missing)

    assert utils.detect_wait_status_mode() == "legacy"


def _ladder(**columns):
    n = len(next(iter(columns.values())))
    arr = np.zeros(n, dtype=[(name, "f8") for name in columns])
    for name, values in columns.items():
        arr[name] = values
    return arr


@pytest.mark.parametrize(
    ("columns", "expected"),
    [
        ({"px": [100.0, 100.5, 101.5, 100.5]}, 0.5),
        ({"bid_px": [10.0, 10.25], "ask_px": [10.5, 10.75]}, 0.25),
        ({"px": [100.0, 100.0]}, 1.0),
        ({"px": [0.0, -1.0, float("nan")]}, 1.0),
        ({"qty": [1.0, 2.0]}, 1.0),
    ],
)
def test_tick_size_is_the_smallest_gap_between_distinct_positive_prices(columns, expected):
    assert utils.infer_tick_size_from_data(_ladder(**columns)) == pytest.approx(expected)


def test_tick_size_reads_a_saved_array_and_an_npz_container(tmp_path):
    arr = _ladder(px=[200.0, 200.2, 200.6])
    npy = tmp_path / "research.npy"
    npz = tmp_path / "hftbt.npz"
    np.save(npy, arr)
    np.savez(npz, data=arr)

    assert utils.infer_tick_size_from_data(str(npy)) == pytest.approx(0.2)
    assert utils.infer_tick_size_from_data(str(npz)) == pytest.approx(0.2)


def test_tick_size_falls_back_to_one_when_the_source_cannot_be_loaded(tmp_path):
    assert utils.infer_tick_size_from_data(str(tmp_path / "missing.npy")) == 1.0


def test_tick_size_only_looks_at_the_first_twenty_thousand_rows():
    prices = np.concatenate([np.full(20_000, 100.0), [100.25, 100.5]])

    assert utils.infer_tick_size_from_data(_ladder(px=prices)) == 1.0
