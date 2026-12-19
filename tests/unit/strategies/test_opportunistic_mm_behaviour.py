"""OpportunisticMM gating: toxicity filter, cancel on tightening, feature cache and sampled logging."""

from __future__ import annotations

import itertools
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hft_platform.contracts.strategy import IntentType, OrderIntent
from hft_platform.events import FeatureUpdateEvent
from hft_platform.strategies import opportunistic_mm
from hft_platform.strategies.opportunistic_mm import OpportunisticMM
from hft_platform.strategies.simple_mm import SimpleMarketMaker
from hft_platform.strategy.base import QUALITY_FLAGS_CORRUPT, StrategyContext

PTS = 10_000
SYMBOL = "TMFD6"
IDX_BID_QTY = 8
IDX_ASK_QTY = 9
IDX_AUTOCOV = 17
IDX_TOB_SURVIVAL = 18
IDX_TOXICITY = 21


def stats(spread_pts=6, bid=23_000 * PTS, mid_x2=None, spread_scaled=None):
    ask = bid + spread_pts * PTS
    return SimpleNamespace(
        symbol=SYMBOL,
        mid_price_x2=bid + ask if mid_x2 is None else mid_x2,
        spread_scaled=spread_pts * PTS if spread_scaled is None else spread_scaled,
        best_bid=bid,
        best_ask=ask,
        imbalance=0.1234567,
    )


def features(toxicity=0, autocov=-5, tob_ms=100, bid_qty=5, ask_qty=5, flags=0, size=22, values=True):
    row = [0] * 22
    row[IDX_BID_QTY] = bid_qty
    row[IDX_ASK_QTY] = ask_qty
    row[IDX_AUTOCOV] = autocov
    row[IDX_TOB_SURVIVAL] = tob_ms
    row[IDX_TOXICITY] = toxicity
    return FeatureUpdateEvent(
        symbol=SYMBOL,
        ts=0,
        local_ts=0,
        seq=1,
        feature_set_id="lob_shared_v3",
        schema_version=3,
        changed_mask=0,
        warmup_ready_mask=0,
        quality_flags=flags,
        feature_ids=tuple(f"f{i}" for i in range(size)),
        values=tuple(row[:size]) if values else None,
    )


@pytest.fixture
def delegated(monkeypatch):
    calls = []
    monkeypatch.setattr(SimpleMarketMaker, "on_stats", lambda self, event: calls.append(event))
    return calls


def ctx_with_ids():
    counter = itertools.count(1)

    def factory(**kwargs):
        return OrderIntent(
            intent_id=next(counter),
            strategy_id="opmm",
            symbol=str(kwargs["symbol"]),
            intent_type=kwargs["intent_type"],
            side=kwargs["side"],
            price=kwargs["price"],
            qty=kwargs["qty"],
            tif=kwargs["tif"],
            target_order_id=kwargs["target_order_id"],
            price_type=kwargs["price_type"],
        )

    return StrategyContext(
        positions={}, strategy_id="opmm", intent_factory=factory, price_scaler=lambda symbol, price: int(price)
    )


@pytest.mark.parametrize(
    ("toxicity", "enabled", "passes"),
    [(700, True, True), (701, True, False), (900, False, True)],
)
def test_toxicity_filter_blocks_only_above_the_ceiling_when_enabled(delegated, toxicity, enabled, passes):
    mm = OpportunisticMM(strategy_id="opmm", toxicity_filter_enabled=enabled)
    mm.on_features(features(toxicity=toxicity))
    event = stats()

    mm.on_stats(event)

    assert delegated == ([event] if passes else [])
    assert mm._toxicity_blocked_count == (0 if passes else 1)
    assert mm._gate_passed_count == (1 if passes else 0)


@pytest.mark.parametrize("cached", [None, 21])
def test_toxicity_filter_is_permissive_without_a_usable_feature_row(delegated, cached):
    mm = OpportunisticMM(strategy_id="opmm", toxicity_filter_enabled=True)
    if cached is not None:
        mm.on_features(features(toxicity=999, size=cached))
    mm.on_stats(stats())
    assert len(delegated) == 1
    assert mm._toxicity_blocked_count == 0


def test_reversal_filter_ignores_depth_ratio_for_an_empty_touch(delegated):
    mm = OpportunisticMM(strategy_id="opmm", reversal_filter_enabled=True)
    mm.on_features(features(bid_qty=0, ask_qty=0))
    mm.on_stats(stats())
    assert len(delegated) == 1
    assert mm._reversal_blocked_count == 0


@pytest.mark.parametrize(
    ("row", "blocked"),
    [
        ({"autocov": 0}, True),
        ({"autocov": -1, "tob_ms": 2001}, True),
        ({"autocov": -1, "bid_qty": 1, "ask_qty": 9}, True),
        ({"autocov": -1, "tob_ms": 2000, "bid_qty": 3, "ask_qty": 7}, False),
    ],
)
def test_reversal_filter_gates_on_autocovariance_survival_and_depth_ratio(delegated, row, blocked):
    mm = OpportunisticMM(strategy_id="opmm", reversal_filter_enabled=True)
    mm.on_features(features(**row))
    mm.on_stats(stats())
    assert (len(delegated) == 0) is blocked
    assert mm._reversal_blocked_count == (1 if blocked else 0)


def test_corrupt_or_empty_feature_updates_are_not_cached():
    mm = OpportunisticMM(strategy_id="opmm")
    mm.on_features(features(values=False))
    mm.on_features(features(flags=QUALITY_FLAGS_CORRUPT))
    assert mm._feature_cache == {}
    good = features(toxicity=3)
    mm.on_features(good)
    assert mm._feature_cache[SYMBOL] == good.values


def test_tightening_cancels_both_resting_quotes_once():
    mm = OpportunisticMM(strategy_id="opmm")
    ctx = ctx_with_ids()
    mm.ctx = ctx
    mm._bid_oid = "bid-1"
    mm._ask_oid = "ask-1"

    mm.on_stats(stats(spread_pts=4))

    cancels = [(i.intent_type, i.target_order_id) for i in mm._generated_intents]
    assert cancels == [(IntentType.CANCEL, "bid-1"), (IntentType.CANCEL, "ask-1")]
    assert mm._bid_oid is None and mm._ask_oid is None
    assert mm._gate_blocked_count == 1

    mm.on_stats(stats(spread_pts=4))
    assert len(mm._generated_intents) == 2
    assert mm._gate_blocked_count == 2


@pytest.mark.parametrize(
    ("kwargs", "expected_event"),
    [
        ({"mid_x2": None, "spread_scaled": None}, "opmm_invalid_data"),
        ({"mid_x2": 0}, "opmm_zero_price"),
        ({"spread_scaled": 0}, "opmm_zero_price"),
    ],
)
def test_invalid_books_are_counted_and_only_every_500th_is_logged(delegated, monkeypatch, kwargs, expected_event):
    log = MagicMock()
    monkeypatch.setattr(opportunistic_mm, "logger", log)
    mm = OpportunisticMM(strategy_id="opmm")
    event = stats(**kwargs)
    if "mid_x2" in kwargs and kwargs["mid_x2"] is None:
        event.mid_price_x2 = None
        event.spread_scaled = None
    log.reset_mock()

    mm.on_stats(event)
    mm.on_stats(event)

    assert delegated == []
    assert mm._invalid_data_count == 2
    logged = [c.args[0] for c in log.debug.call_args_list]
    assert logged == [expected_event]


def test_quoting_is_logged_for_the_first_ten_passes_and_every_hundredth_after(delegated, monkeypatch):
    log = MagicMock()
    monkeypatch.setattr(opportunistic_mm, "logger", log)
    mm = OpportunisticMM(strategy_id="opmm")
    log.reset_mock()
    for _ in range(101):
        mm.on_stats(stats())
    quoting = [c.kwargs["gate_passed_n"] for c in log.info.call_args_list if c.args[0] == "opmm_quoting"]
    assert quoting == [*range(1, 11), 100]
    assert len(delegated) == 101
    sampled = [c for c in log.info.call_args_list if c.args[0] == "opmm_stats_sample"]
    assert len(sampled) == 1
    assert sampled[0].kwargs["imbalance"] == 0.123
