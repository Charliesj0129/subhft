"""BaseStrategy / StrategyContext fallbacks: price scaling, optional sources, unbound families and cancel tracking."""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from hft_platform.contracts.execution import FillEvent, OrderEvent, OrderStatus
from hft_platform.contracts.execution import Side as ExecSide
from hft_platform.contracts.strategy import IntentType, OrderIntent, Side
from hft_platform.events import FeatureUpdateEvent, MetaData, TickEvent
from hft_platform.strategy import base as base_mod
from hft_platform.strategy.base import BaseStrategy, StrategyContext


def intent_factory(**kwargs) -> OrderIntent:
    return OrderIntent(
        intent_id=1,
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


def make_ctx(**sources) -> StrategyContext:
    scaler = sources.pop("price_scaler", lambda symbol, price: int(price * 10_000))
    return StrategyContext(positions={}, strategy_id="s", intent_factory=intent_factory, price_scaler=scaler, **sources)


class Plain(BaseStrategy):
    pass


def make_tick(symbol: str) -> TickEvent:
    return TickEvent(
        meta=MetaData(seq=1, source_ts=0, local_ts=0, topic="tick"), symbol=symbol, price=1, volume=1, total_volume=1
    )


class TestPlaceOrderPricing:
    def test_scaled_int_prices_pass_through_untouched(self):
        scaler = MagicMock()
        intent = make_ctx(price_scaler=scaler).place_order(symbol="TXFD6", side=Side.BUY, price=170_000_000, qty=1)
        assert intent.price == 170_000_000
        scaler.assert_not_called()

    def test_decimal_prices_are_scaled_by_the_symbol_scaler(self):
        calls = []

        def scaler(symbol, price):
            calls.append((symbol, price))
            return 12_345

        intent = make_ctx(price_scaler=scaler).place_order(
            symbol="TXFD6", side=Side.SELL, price=Decimal("1.2345"), qty=2
        )
        assert intent.price == 12_345 and intent.qty == 2 and intent.side == Side.SELL
        assert calls == [("TXFD6", Decimal("1.2345"))]

    def test_float_prices_are_rejected_in_strict_mode(self, monkeypatch):
        monkeypatch.setattr(base_mod, "_STRICT_PRICE", True)
        with pytest.raises(TypeError, match="Float price rejected"):
            make_ctx().place_order(symbol="TXFD6", side=Side.BUY, price=17000.5, qty=1)

    def test_float_prices_are_warned_and_scaled_outside_strict_mode(self, monkeypatch):
        monkeypatch.setattr(base_mod, "_STRICT_PRICE", False)
        log = MagicMock()
        monkeypatch.setattr(base_mod, "logger", log)
        calls = []

        def scaler(symbol, price):
            calls.append(price)
            return 99

        intent = make_ctx(price_scaler=scaler).place_order(symbol="TXFD6", side=Side.BUY, price=100.5, qty=1)

        assert intent.price == 99
        assert calls == [Decimal("100.5")]
        log.warning.assert_called_once_with(
            "Float price deprecated - use int (scaled) or Decimal", symbol="TXFD6", price=100.5
        )


class TestOptionalSources:
    @pytest.mark.parametrize(
        ("method", "args"),
        [
            ("get_l1_scaled", ("TXFD6",)),
            ("get_feature", ("TXFD6", "f")),
            ("get_feature_view", ("TXFD6",)),
            ("get_feature_tuple", ("TXFD6",)),
            ("get_feature_set_id", ()),
            ("get_feature_profile_id", ()),
        ],
    )
    def test_missing_sources_return_none(self, method, args):
        assert getattr(make_ctx(), method)(*args) is None

    def test_present_sources_are_passed_through_with_their_arguments(self):
        ctx = make_ctx(
            lob_l1_source=lambda symbol: (symbol, 1),
            feature_source=lambda symbol, fid: f"{symbol}:{fid}",
            feature_view_source=lambda symbol: {"s": symbol},
            feature_tuple_source=lambda symbol: (symbol,),
            feature_set_source=lambda: "set-1",
            feature_profile_source=lambda: "profile-1",
        )
        assert ctx.get_l1_scaled("A") == ("A", 1)
        assert ctx.get_feature("A", "f") == "A:f"
        assert ctx.get_feature_view("A") == {"s": "A"}
        assert ctx.get_feature_tuple("A") == ("A",)
        assert ctx.get_feature_set_id() == "set-1"
        assert ctx.get_feature_profile_id() == "profile-1"
        assert ctx.scale_price("A", 2) == 20_000

    @pytest.mark.parametrize("method", ["get_feature_set_id", "get_feature_profile_id"])
    def test_failing_id_sources_degrade_to_none(self, method):
        def boom():
            raise RuntimeError("engine down")

        ctx = make_ctx(feature_set_source=boom, feature_profile_source=boom)
        assert getattr(ctx, method)() is None

    def test_a_failing_staleness_counter_never_changes_the_answer(self):
        counter = MagicMock()
        counter.inc.side_effect = RuntimeError("metrics down")
        ctx = make_ctx(feature_staleness_source=lambda symbol: None, staleness_counter=counter)
        assert ctx.is_feature_stale("TXFD6", 1) is True
        counter.inc.assert_called_once_with()

    def test_a_failing_publish_sink_is_swallowed(self):
        sink = MagicMock(side_effect=RuntimeError("sink down"))
        make_ctx(publish_sink=sink).publish_state("chan", {"k": 1})
        sink.assert_called_once_with("chan", {"k": 1})


class TestDispatch:
    def test_unhandled_event_types_and_default_handlers_emit_nothing(self):
        strategy = Plain("s")
        ctx = make_ctx()
        tick = make_tick("A")
        feature = FeatureUpdateEvent(
            symbol="A",
            ts=0,
            local_ts=0,
            seq=1,
            feature_set_id="x",
            schema_version=1,
            changed_mask=0,
            warmup_ready_mask=0,
            quality_flags=0,
            feature_ids=(),
            values=(),
        )
        assert strategy.handle_event(ctx, tick) == []
        assert strategy.handle_event(ctx, feature) == []
        assert strategy.handle_event(ctx, object()) == []

    def test_unbound_family_drops_market_data_and_warns_once(self, monkeypatch):
        log = MagicMock()
        monkeypatch.setattr(base_mod, "logger", log)
        strategy = Plain("s")
        strategy.contract_families = ("TMF",)
        ctx = make_ctx()
        tick = make_tick("TXO40900U6")

        assert strategy.handle_event(ctx, tick) == []
        assert strategy.handle_event(ctx, tick) == []

        assert strategy._unbound_dispatch_skipped == 2
        log.warning.assert_called_once_with(
            "strategy_market_data_skipped_unbound_family",
            strategy_id="s",
            symbol="TXO40900U6",
            families=["TMF"],
        )


def terminal_order(order_id: str, status=OrderStatus.CANCELLED) -> OrderEvent:
    return OrderEvent(
        order_id=order_id,
        strategy_id="s",
        symbol="A",
        status=status,
        submitted_qty=1,
        filled_qty=0,
        remaining_qty=0,
        price=1,
        side=ExecSide.BUY,
        ingest_ts_ns=0,
        broker_ts_ns=0,
    )


class TestCancelTracking:
    @pytest.mark.parametrize(
        ("inflight", "cleared_id", "remaining"),
        [
            ({"abc"}, "abc", set()),
            ({"abc"}, "abcdef", set()),
            ({"abcdef"}, "abc", set()),
            ({"abc", "xyz"}, "abc-1", {"xyz"}),
            ({"abc"}, "zzz", {"abc"}),
            ({"abc"}, "", {"abc"}),
            (set(), "abc", set()),
        ],
    )
    def test_clearing_matches_exact_or_prefix_related_ids_only(self, inflight, cleared_id, remaining):
        strategy = Plain("s")
        strategy._cancel_inflight_targets = set(inflight)
        strategy._clear_cancel_inflight_target(cleared_id)
        assert strategy._cancel_inflight_targets == remaining

    def test_a_cancel_intent_carries_the_zero_price_zero_quantity_buy_convention(self):
        strategy = Plain("s")
        strategy.ctx = make_ctx()

        strategy.cancel("A", 42)

        (intent,) = strategy._generated_intents
        assert (intent.symbol, intent.side, intent.price, intent.qty) == ("A", Side.BUY, 0, 0)
        assert (intent.intent_type, intent.target_order_id) == (IntentType.CANCEL, "42")

    def test_a_cancel_is_sent_once_until_the_order_goes_terminal(self):
        strategy = Plain("s")
        ctx = make_ctx()
        strategy.ctx = ctx
        strategy.cancel("A", "o-1")
        strategy.cancel("A", "o-1")
        assert [(i.intent_type, i.target_order_id) for i in strategy._generated_intents] == [(IntentType.CANCEL, "o-1")]

        strategy.handle_event(ctx, terminal_order("o-1"))
        strategy.cancel("A", "o-1")
        assert len(strategy._generated_intents) == 1
        assert strategy._cancel_inflight_targets == {"o-1"}

    def test_a_fill_also_releases_the_inflight_cancel_marker(self):
        strategy = Plain("s")
        ctx = make_ctx()
        strategy.cancel("A", "o-2")
        strategy.ctx = ctx
        strategy.cancel("A", "o-2")
        fill = FillEvent(
            fill_id="f",
            account_id="a",
            order_id="o-2",
            strategy_id="s",
            symbol="A",
            side=Side.BUY,
            qty=1,
            price=1,
            fee=0,
            tax=0,
            ingest_ts_ns=0,
            match_ts_ns=1,
        )
        strategy.handle_event(ctx, fill)
        assert strategy._cancel_inflight_targets == set()
