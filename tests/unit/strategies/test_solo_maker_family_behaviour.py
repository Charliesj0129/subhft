"""Quoting, inventory and feedback behaviour shared by the C14, C33, C60 and C63 solo makers."""

from __future__ import annotations

import itertools
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import IntentType, OrderIntent, RiskFeedback, Side
from hft_platform.events import GapEvent, LOBStatsEvent
from hft_platform.strategies import (
    c14_txf_frontmonth_maker,
    c33_txfd6_solo_maker,
    c60_tmfd6_solo_maker,
    c63_txfd6_tight_spread_maker,
)
from hft_platform.strategy.base import StrategyContext

PTS = 10_000
BID = 17_500 * PTS
ASK = BID + 6 * PTS

FAMILY = [
    pytest.param(
        c14_txf_frontmonth_maker, c14_txf_frontmonth_maker.C14TxfFrontMonthMakerStrategy, 3, 3, "c14", id="c14"
    ),
    pytest.param(c33_txfd6_solo_maker, c33_txfd6_solo_maker.C33TxfD6SoloMaker, 1, 5, "c33", id="c33"),
    pytest.param(c60_tmfd6_solo_maker, c60_tmfd6_solo_maker.C60TmfD6SoloMakerMinimal, 2, 5, "c60", id="c60"),
    pytest.param(
        c63_txfd6_tight_spread_maker, c63_txfd6_tight_spread_maker.C63TxfD6TightSpreadMaker, 3, 3, "c63", id="c63"
    ),
]
COERCING = [p for p in FAMILY if p.id != "c14"]


def make_ctx(strategy_id: str) -> StrategyContext:
    counter = itertools.count(1)

    def intent_factory(**kwargs: object) -> OrderIntent:
        return OrderIntent(
            intent_id=next(counter),
            strategy_id=str(kwargs["strategy_id"]),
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
        positions={},
        strategy_id=strategy_id,
        intent_factory=intent_factory,
        price_scaler=lambda symbol, price: int(price * PTS),
    )


def stats(symbol="TXFD6", best_bid=BID, best_ask=ASK, imbalance=0.0, **overrides) -> LOBStatsEvent:
    values = {
        "symbol": symbol,
        "ts": 0,
        "imbalance": imbalance,
        "best_bid": best_bid,
        "best_ask": best_ask,
        "bid_depth": 10,
        "ask_depth": 10,
        "mid_price_x2": best_bid + best_ask,
        "spread_scaled": best_ask - best_bid,
    }
    values.update(overrides)
    return LOBStatsEvent(**values)


def fill(side: Side, qty: int = 1, symbol: str = "TXFD6") -> FillEvent:
    return FillEvent(
        fill_id=f"f-{side.name}-{qty}",
        account_id="acct",
        order_id="o1",
        strategy_id="s",
        symbol=symbol,
        side=side,
        qty=qty,
        price=BID,
        fee=0,
        tax=0,
        ingest_ts_ns=0,
        match_ts_ns=1,
    )


def feedback(side: Side, symbol: str = "TXFD6") -> RiskFeedback:
    return RiskFeedback(
        intent_id=1, strategy_id="s", symbol=symbol, reason_code="r", timestamp_ns=0, side=side, was_approved=False
    )


def build(cls, **params):
    return cls("s", **params)


def quotes(intents):
    return [(i.side, i.price, i.qty, i.intent_type) for i in intents]


@pytest.mark.parametrize(("module", "cls", "max_pos", "threshold", "tag"), FAMILY)
class TestFamilyQuoting:
    def test_defaults_and_quote_at_the_touch(self, module, cls, max_pos, threshold, tag):
        strategy = build(cls, subscribe_symbols=["TXFD6"])
        assert strategy._max_pos == max_pos
        assert strategy._spread_threshold_pts == threshold
        assert strategy._symbols_set == frozenset({"TXFD6"})
        ctx = make_ctx("s")

        intents = strategy.handle_event(ctx, stats())

        assert quotes(intents) == [(Side.BUY, BID, 1, IntentType.NEW), (Side.SELL, ASK, 1, IntentType.NEW)]
        assert strategy._pending_buy["TXFD6"] == 1 and strategy._pending_sell["TXFD6"] == 1
        assert strategy._quotes_posted == 2

    def test_an_unchanged_book_is_not_requoted(self, module, cls, max_pos, threshold, tag):
        strategy = build(cls)
        ctx = make_ctx("s")
        strategy.handle_event(ctx, stats())
        assert strategy.handle_event(ctx, stats()) == []
        assert strategy._quotes_posted == 2

    @pytest.mark.parametrize(
        "overrides",
        [
            {"mid_price_x2": None},
            {"spread_scaled": None},
            {"mid_price_x2": 0},
            {"spread_scaled": 0},
            {"best_bid": 0},
            {"best_ask": 0},
        ],
    )
    def test_invalid_stats_are_ignored_but_counted(self, module, cls, max_pos, threshold, tag, overrides):
        strategy = build(cls)
        values = {
            "symbol": "TXFD6",
            "mid_price_x2": BID + ASK,
            "spread_scaled": ASK - BID,
            "best_bid": BID,
            "best_ask": ASK,
            "imbalance": 0.0,
        }
        values.update(overrides)

        strategy.on_stats(SimpleNamespace(**values))

        assert strategy._stats_count == 1
        assert strategy._spread_blocked == 0 and strategy._quotes_posted == 0
        assert strategy._pending_buy == {} and strategy._pending_sell == {}

    def test_spread_gate_blocks_below_the_threshold_only(self, module, cls, max_pos, threshold, tag):
        strategy = build(cls)
        ctx = make_ctx("s")
        narrow = stats(best_ask=BID + threshold * PTS - 1)
        assert strategy.handle_event(ctx, narrow) == []
        assert strategy._spread_blocked == 1
        exact = stats(best_ask=BID + threshold * PTS)
        assert len(strategy.handle_event(ctx, exact)) == 2
        assert strategy._spread_blocked == 1

    def test_inventory_skew_shifts_both_quotes_by_two_tenths_of_a_tick_per_lot(
        self, module, cls, max_pos, threshold, tag
    ):
        strategy = build(cls, max_pos=3)
        ctx = make_ctx("s")
        strategy.handle_event(ctx, fill(Side.BUY, qty=2))
        intents = strategy.handle_event(ctx, stats())
        assert quotes(intents) == [
            (Side.BUY, BID - 4_000, 1, IntentType.NEW),
            (Side.SELL, ASK - 4_000, 1, IntentType.NEW),
        ]

    def test_position_cap_blocks_the_side_that_would_exceed_it(self, module, cls, max_pos, threshold, tag):
        strategy = build(cls, max_pos=1)
        ctx = make_ctx("s")
        strategy.handle_event(ctx, fill(Side.BUY, qty=1))
        intents = strategy.handle_event(ctx, stats())
        assert [i.side for i in intents] == [Side.SELL]

        short = build(cls, max_pos=1)
        short.handle_event(ctx, fill(Side.SELL, qty=1))
        assert [i.side for i in short.handle_event(ctx, stats())] == [Side.BUY]

    def test_pending_orders_count_against_the_cap(self, module, cls, max_pos, threshold, tag):
        strategy = build(cls, max_pos=1)
        ctx = make_ctx("s")
        strategy.handle_event(ctx, stats())
        moved = stats(best_bid=BID + PTS, best_ask=ASK + PTS)
        assert strategy.handle_event(ctx, moved) == []
        assert strategy._pending_buy["TXFD6"] == 1 and strategy._pending_sell["TXFD6"] == 1

    def test_fills_move_position_release_pending_and_allow_requote(self, module, cls, max_pos, threshold, tag):
        strategy = build(cls, max_pos=3)
        ctx = make_ctx("s")
        strategy.handle_event(ctx, stats())
        strategy.handle_event(ctx, fill(Side.BUY))
        assert strategy._local_pos["TXFD6"] == 1
        assert strategy._pending_buy["TXFD6"] == 0
        assert "TXFD6" not in strategy._last_bid
        strategy.handle_event(ctx, fill(Side.SELL, qty=3))
        assert strategy._local_pos["TXFD6"] == -2
        assert strategy._pending_sell["TXFD6"] == 0
        assert "TXFD6" not in strategy._last_ask

    def test_risk_rejection_releases_one_pending_lot_without_going_negative(self, module, cls, max_pos, threshold, tag):
        strategy = build(cls, max_pos=3)
        ctx = make_ctx("s")
        strategy.handle_event(ctx, stats())
        strategy.on_risk_feedback(feedback(Side.BUY))
        assert strategy._pending_buy["TXFD6"] == 0 and "TXFD6" not in strategy._last_bid
        strategy.on_risk_feedback(feedback(Side.BUY))
        assert strategy._pending_buy["TXFD6"] == 0
        strategy.on_risk_feedback(feedback(Side.SELL))
        assert strategy._pending_sell["TXFD6"] == 0 and "TXFD6" not in strategy._last_ask
        assert strategy._pending_sell["TXFD6"] == 0

    def test_an_event_without_a_trade_side_changes_nothing(self, module, cls, max_pos, threshold, tag):
        strategy = build(cls, max_pos=3)
        ctx = make_ctx("s")
        strategy.handle_event(ctx, stats())
        before = (dict(strategy._local_pos), dict(strategy._pending_buy), dict(strategy._pending_sell))
        strategy.on_fill(SimpleNamespace(symbol="TXFD6", side=None, qty=1))
        strategy.on_risk_feedback(SimpleNamespace(symbol="TXFD6", side=None))
        assert (dict(strategy._local_pos), dict(strategy._pending_buy), dict(strategy._pending_sell)) == before
        assert strategy._last_bid["TXFD6"] == BID and strategy._last_ask["TXFD6"] == ASK

    def test_a_gap_clears_transient_state_but_keeps_the_position(self, module, cls, max_pos, threshold, tag):
        strategy = build(cls, max_pos=3)
        ctx = make_ctx("s")
        strategy.handle_event(ctx, fill(Side.BUY))
        strategy.handle_event(ctx, stats())
        strategy.handle_event(ctx, GapEvent(missed_count=4, first_missed_seq=1, last_missed_seq=4, ts=0))
        assert strategy._pending_buy == {} and strategy._pending_sell == {}
        assert strategy._last_bid == {} and strategy._last_ask == {}
        assert strategy._local_pos["TXFD6"] == 1

    def test_the_stats_log_line_is_emitted_for_the_first_event_of_each_interval(
        self, module, cls, max_pos, threshold, tag, monkeypatch
    ):
        logger = MagicMock()
        monkeypatch.setattr(module, "logger", logger)
        strategy = build(cls)
        ctx = make_ctx("s")
        strategy.handle_event(ctx, stats())
        strategy.handle_event(ctx, stats())
        events = [call.args[0] for call in logger.info.call_args_list]
        assert events.count(f"{tag}_stats") == 1
        first = next(call for call in logger.info.call_args_list if call.args[0] == f"{tag}_stats")
        assert first.kwargs["symbol"] == "TXFD6"
        assert first.kwargs["spread_pts"] == 6
        assert first.kwargs["quotes"] == 2


@pytest.mark.parametrize(("module", "cls", "max_pos", "threshold", "tag"), COERCING)
class TestFamilyParameterCoercion:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [(True, 1), ("4", 4), (2.9, 2), ("abc", None), (None, None), ([1], None), (object(), None)],
    )
    def test_integer_parameters_are_coerced_or_fall_back(self, module, cls, max_pos, threshold, tag, raw, expected):
        strategy = build(cls, max_pos=raw)
        assert strategy._max_pos == (max_pos if expected is None else expected)

    @pytest.mark.parametrize(
        ("raw", "expected"), [(0.25, 0.25), ("0.5", 0.5), ("bad", 0.05), (None, 0.05), ([1], 0.05)]
    )
    def test_queue_share_is_coerced_or_falls_back(self, module, cls, max_pos, threshold, tag, raw, expected):
        assert build(cls, queue_share=raw)._queue_share_info == expected

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("TXFD6", {"TXFD6"}),
            (("TXFD6", "TXFE6"), {"TXFD6", "TXFE6"}),
            ({"TXFD6"}, {"TXFD6"}),
            (frozenset({"TXFD6"}), {"TXFD6"}),
            ({"TXFD6": 1}, set()),
            (None, set()),
        ],
    )
    def test_symbol_sets_accept_text_or_collections(self, module, cls, max_pos, threshold, tag, raw, expected):
        strategy = build(cls, subscribe_symbols=raw)
        assert strategy._symbols_set == frozenset(expected)

    def test_symbols_key_is_the_fallback_and_variant_none_keeps_the_default(self, module, cls, max_pos, threshold, tag):
        strategy = build(cls, symbols=["TXFD6"], variant=None)
        assert strategy._symbols_set == frozenset({"TXFD6"})
        assert strategy._variant_label == build(cls)._variant_label
        assert build(cls, variant="custom")._variant_label == "custom"


def test_c60_widens_the_light_side_when_the_book_is_imbalanced():
    ctx = make_ctx("s")
    strategy = build(c60_tmfd6_solo_maker.C60TmfD6SoloMakerMinimal, max_pos=3)
    bid_heavy = strategy.handle_event(ctx, stats(imbalance=0.5))
    assert quotes(bid_heavy) == [
        (Side.BUY, BID, 1, IntentType.NEW),
        (Side.SELL, ASK + PTS, 1, IntentType.NEW),
    ]
    assert strategy._qi_widen_events == 1

    strategy = build(c60_tmfd6_solo_maker.C60TmfD6SoloMakerMinimal, max_pos=3)
    ask_heavy = strategy.handle_event(ctx, stats(imbalance=-0.5))
    assert quotes(ask_heavy) == [
        (Side.BUY, BID - PTS, 1, IntentType.NEW),
        (Side.SELL, ASK, 1, IntentType.NEW),
    ]


@pytest.mark.parametrize(
    ("params", "event_kwargs"),
    [
        ({}, {"imbalance": 0.1}),
        ({}, {"imbalance": -0.1}),
        ({}, {"imbalance": None}),
        ({"enable_qi_layer": False}, {"imbalance": 0.9}),
        ({"qi_skew_threshold": 0.95}, {"imbalance": 0.9}),
    ],
)
def test_c60_leaves_quotes_at_the_touch_when_imbalance_is_neutral_or_disabled(params, event_kwargs):
    strategy = build(c60_tmfd6_solo_maker.C60TmfD6SoloMakerMinimal, max_pos=3, **params)
    intents = strategy.handle_event(make_ctx("s"), stats(**event_kwargs))
    assert quotes(intents) == [(Side.BUY, BID, 1, IntentType.NEW), (Side.SELL, ASK, 1, IntentType.NEW)]
    assert strategy._qi_widen_events == 0
