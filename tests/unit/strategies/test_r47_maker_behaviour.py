"""Behavioural tests for R47MakerStrategy gates, stale-quote cleanup, inflight tracking and metrics."""

from __future__ import annotations

import itertools
from types import SimpleNamespace

import pytest

from hft_platform.contracts.execution import FillEvent, OrderEvent, OrderStatus
from hft_platform.contracts.strategy import IntentType, OrderIntent, RiskFeedback, Side
from hft_platform.events import FeatureUpdateEvent, LOBStatsEvent
from hft_platform.strategies.r47_maker import R47MakerStrategy
from hft_platform.strategy.base import StrategyContext

SYMBOL = "TMFD6"
PTS = 10_000
MID_X2 = 20_000_000
SPREAD = 6 * PTS
BID_QUOTE = 9_970_000
ASK_QUOTE = 10_030_000
IDX_BID_QTY = 8
IDX_ASK_QTY = 9
IDX_TOXICITY = 21


def make_ctx(strategy_id: str = "r47_maker") -> StrategyContext:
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
        price_scaler=lambda symbol, price: int(price * 10_000),
    )


class RecordingChild:
    def __init__(self, calls: list, labels: dict) -> None:
        self.calls = calls
        self.labels = labels

    def set(self, value: float) -> None:
        self.calls.append(("set", self.labels, value))

    def inc(self, value: float = 1) -> None:
        self.calls.append(("inc", self.labels, value))


class RecordingMetric:
    def __init__(self) -> None:
        self.calls: list = []

    def labels(self, **labels: str) -> RecordingChild:
        return RecordingChild(self.calls, labels)


def make_strategy(**overrides) -> R47MakerStrategy:
    params = {
        "strategy_id": "r47_maker",
        "quote_cooldown_ms": 0,
        "max_pos": 2,
        "spread_threshold_pts": 5,
        "toxicity_max": 700,
    }
    params.update(overrides)
    strategy = R47MakerStrategy(**params)
    strategy._metric_stale_cancels = None
    strategy._metric_inflight_oids = None
    strategy._metric_pending_qty = None
    strategy._metric_gate_blocked = None
    return strategy


def stats(mid_x2: int = MID_X2, spread: int = SPREAD, imbalance: float = 0.0) -> LOBStatsEvent:
    return LOBStatsEvent(
        symbol=SYMBOL,
        ts=0,
        imbalance=imbalance,
        best_bid=(mid_x2 - spread) // 2,
        best_ask=(mid_x2 + spread) // 2,
        bid_depth=10,
        ask_depth=10,
        mid_price_x2=mid_x2,
        spread_scaled=spread,
    )


def features(bid_qty: int = 0, ask_qty: int = 0, toxicity: int = 0) -> FeatureUpdateEvent:
    values = [0] * 22
    values[IDX_BID_QTY] = bid_qty
    values[IDX_ASK_QTY] = ask_qty
    values[IDX_TOXICITY] = toxicity
    return FeatureUpdateEvent(
        symbol=SYMBOL,
        ts=0,
        local_ts=0,
        seq=1,
        feature_set_id="lob_shared_v3",
        schema_version=3,
        changed_mask=0,
        warmup_ready_mask=0,
        quality_flags=0,
        feature_ids=tuple(f"f{i}" for i in range(22)),
        values=tuple(values),
    )


def order(
    status: OrderStatus, side: Side, order_id: str, remaining_qty: int = 1, client_order_id: str = ""
) -> OrderEvent:
    return OrderEvent(
        order_id=order_id,
        strategy_id="r47_maker",
        symbol=SYMBOL,
        status=status,
        submitted_qty=1,
        filled_qty=0,
        remaining_qty=remaining_qty,
        price=BID_QUOTE,
        side=side,
        ingest_ts_ns=0,
        broker_ts_ns=0,
        client_order_id=client_order_id,
    )


def fill(side: Side, order_id: str = "O1", fill_id: str = "F1", qty: int = 1) -> FillEvent:
    return FillEvent(
        fill_id=fill_id,
        account_id="acct",
        order_id=order_id,
        strategy_id="r47_maker",
        symbol=SYMBOL,
        side=side,
        qty=qty,
        price=BID_QUOTE,
        fee=0,
        tax=0,
        ingest_ts_ns=0,
        match_ts_ns=1,
    )


def quote_both_sides(strategy: R47MakerStrategy, ctx: StrategyContext) -> None:
    quotes = strategy.handle_event(ctx, stats())
    assert [(i.side, i.price) for i in quotes] == [(Side.BUY, BID_QUOTE), (Side.SELL, ASK_QUOTE)]
    strategy.handle_event(ctx, order(OrderStatus.SUBMITTED, Side.BUY, "B1"))
    strategy.handle_event(ctx, order(OrderStatus.SUBMITTED, Side.SELL, "S1"))


def cancel_targets(intents: list[OrderIntent]) -> list[str | None]:
    return [i.target_order_id for i in intents if i.intent_type == IntentType.CANCEL]


@pytest.mark.parametrize(
    ("bid_step", "ask_step", "expected_sides", "expected_suppressed"),
    [
        (0, 10, [Side.SELL], 2),
        (10, 0, [Side.BUY], 2),
        (10, 10, [Side.BUY, Side.SELL], 0),
        (0, 0, [], 2),
    ],
)
def test_queue_depletion_suppresses_only_the_threatened_side(bid_step, ask_step, expected_sides, expected_suppressed):
    strategy = make_strategy(pe_danger_threshold=0.0)
    ctx = make_ctx()
    for step in range(1, 53):
        strategy.handle_event(ctx, features(bid_qty=5 + bid_step * step, ask_qty=5 + ask_step * step))

    assert strategy._queue_suppressed == expected_suppressed
    assert strategy._suppress_bid is (Side.BUY not in expected_sides and expected_suppressed > 0)
    assert strategy._suppress_ask is (Side.SELL not in expected_sides and expected_suppressed > 0)

    intents = strategy.handle_event(ctx, stats())
    assert [i.side for i in intents] == expected_sides
    assert all(i.qty == 1 for i in intents)


@pytest.mark.parametrize(
    ("toxicity", "expected_sides", "expected_blocked"),
    [
        (300, [Side.BUY, Side.SELL], 0),
        (700, [Side.BUY, Side.SELL], 0),
        (701, [], 1),
    ],
)
def test_toxicity_gate_blocks_only_above_the_ceiling(toxicity, expected_sides, expected_blocked):
    strategy = make_strategy(pe_danger_threshold=0.0)
    ctx = make_ctx()
    strategy.handle_event(ctx, features(toxicity=toxicity))
    intents = strategy.handle_event(ctx, stats())
    assert [i.side for i in intents] == expected_sides
    assert strategy._toxicity_blocked == expected_blocked
    assert strategy._spread_blocked == 0


def test_spread_below_threshold_blocks_quotes_and_counts_the_gate():
    strategy = make_strategy()
    intents = strategy.handle_event(make_ctx(), stats(spread=4 * PTS))
    assert intents == []
    assert strategy._spread_blocked == 1
    assert strategy._quotes_sent == 0


def test_unchanged_bid_is_not_requoted_and_its_resting_order_is_kept():
    strategy = make_strategy(stale_quote_max_ticks=10)
    ctx = make_ctx()
    quote_both_sides(strategy, ctx)

    intents = strategy.handle_event(ctx, stats(mid_x2=MID_X2 + 5_000))

    assert [(i.intent_type, i.side, i.price, i.target_order_id) for i in intents] == [
        (IntentType.CANCEL, Side.BUY, 0, "S1"),
        (IntentType.NEW, Side.SELL, 10_040_000, None),
    ]
    assert strategy._pending_buy[SYMBOL] == 1
    assert strategy._pending_sell[SYMBOL] == 2
    assert strategy._last_bid[SYMBOL] == BID_QUOTE
    assert strategy._last_ask[SYMBOL] == 10_040_000
    assert strategy._active_buy_oid[SYMBOL] == "B1"
    assert SYMBOL not in strategy._active_sell_oid


@pytest.mark.parametrize("metric_enabled", [True, False])
def test_stale_quotes_are_cancelled_on_both_sides_when_mid_runs_away(metric_enabled):
    strategy = make_strategy()
    metric = RecordingMetric()
    if metric_enabled:
        strategy._metric_stale_cancels = metric
    ctx = make_ctx()
    quote_both_sides(strategy, ctx)

    intents = strategy.handle_event(ctx, stats(mid_x2=20_200_000, spread=2 * PTS))

    assert [(i.intent_type, i.target_order_id) for i in intents] == [
        (IntentType.CANCEL, "B1"),
        (IntentType.CANCEL, "S1"),
    ]
    assert strategy._stale_cancels == 2
    assert SYMBOL not in strategy._last_bid
    assert SYMBOL not in strategy._last_ask
    assert strategy._inflight_buy_oids[SYMBOL] == set()
    assert strategy._inflight_sell_oids[SYMBOL] == set()
    expected_metric_calls = [
        ("inc", {"strategy": "r47_maker", "side": "BUY"}, 1),
        ("inc", {"strategy": "r47_maker", "side": "SELL"}, 1),
    ]
    assert metric.calls == (expected_metric_calls if metric_enabled else [])


def test_stale_reconciliation_is_off_when_the_tick_distance_is_zero():
    strategy = make_strategy(stale_quote_max_ticks=0)
    ctx = make_ctx()
    quote_both_sides(strategy, ctx)

    intents = strategy.handle_event(ctx, stats(mid_x2=20_200_000, spread=2 * PTS))

    assert intents == []
    assert strategy._stale_cancels == 0
    assert strategy._last_bid[SYMBOL] == BID_QUOTE
    assert strategy._last_ask[SYMBOL] == ASK_QUOTE


@pytest.mark.parametrize(
    ("mid", "spread"),
    [(None, 6 * PTS), (MID_X2, None)],
)
def test_stale_reconciliation_ignores_incomplete_stats(mid, spread):
    strategy = make_strategy()
    ctx = make_ctx()
    quote_both_sides(strategy, ctx)
    strategy.ctx = ctx

    strategy._reconcile_stale_quotes(SimpleNamespace(symbol=SYMBOL, mid_price_x2=mid, spread_scaled=spread))

    assert strategy._generated_intents == []
    assert strategy._stale_cancels == 0
    assert strategy._last_bid[SYMBOL] == BID_QUOTE


@pytest.mark.parametrize(
    ("mid", "spread"),
    [(None, 6 * PTS), (MID_X2, None)],
)
def test_quote_generation_refuses_incomplete_stats(mid, spread):
    strategy = make_strategy()
    strategy.ctx = make_ctx()

    strategy._generate_quotes(SYMBOL, SimpleNamespace(mid_price_x2=mid, spread_scaled=spread), strategy._get_pe(SYMBOL))

    assert strategy._generated_intents == []
    assert strategy._last_quote_ns == {}
    assert strategy._pending_buy == {}


def test_oversized_dedup_window_with_tiny_cap_evicts_every_key():
    strategy = make_strategy()
    strategy._FILL_DEDUP_MAX = 1
    ctx = make_ctx()

    strategy.handle_event(ctx, fill(Side.BUY, fill_id="F1"))
    assert len(strategy._seen_fill_ids) == 1

    strategy.handle_event(ctx, fill(Side.BUY, fill_id="F2"))
    assert strategy._seen_fill_ids == set()
    assert strategy._local_pos[SYMBOL] == 2


def test_duplicate_fill_is_counted_once_while_its_key_is_remembered():
    strategy = make_strategy()
    ctx = make_ctx()
    strategy.handle_event(ctx, fill(Side.BUY, fill_id="F1"))
    strategy.handle_event(ctx, fill(Side.BUY, fill_id="F1"))
    assert strategy._local_pos[SYMBOL] == 1


def test_ttl_release_keys_are_trimmed_when_the_cap_is_tiny():
    strategy = make_strategy()
    strategy._TTL_RELEASED_MAX = 1
    strategy._pending_buy[SYMBOL] = 2

    def ttl_feedback(intent_id: int) -> RiskFeedback:
        return RiskFeedback(
            intent_id=intent_id,
            strategy_id="r47_maker",
            symbol=SYMBOL,
            reason_code="live_order_ttl_expired",
            timestamp_ns=0,
            side=Side.BUY,
        )

    strategy.on_risk_feedback(ttl_feedback(7))
    assert strategy._ttl_released_keys == {"r47_maker:7"}
    assert strategy._pending_buy[SYMBOL] == 1

    strategy.on_risk_feedback(ttl_feedback(8))
    assert strategy._ttl_released_keys == set()
    assert strategy._pending_buy[SYMBOL] == 0


def test_inflight_oid_tracking_works_without_a_metrics_registry():
    strategy = make_strategy()
    ctx = make_ctx()

    strategy.handle_event(ctx, order(OrderStatus.SUBMITTED, Side.BUY, "A1"))
    strategy.handle_event(ctx, order(OrderStatus.SUBMITTED, Side.SELL, "A2"))

    assert strategy._inflight_buy_oids[SYMBOL] == {"A1"}
    assert strategy._inflight_sell_oids[SYMBOL] == {"A2"}
    assert strategy._active_buy_oid[SYMBOL] == "A1"
    assert strategy._active_sell_oid[SYMBOL] == "A2"


def test_inflight_gauge_follows_submitted_and_terminal_orders():
    strategy = make_strategy()
    gauge = RecordingMetric()
    strategy._metric_inflight_oids = gauge
    ctx = make_ctx()
    buy_labels = {"strategy": "r47_maker", "side": "BUY"}

    strategy.handle_event(ctx, order(OrderStatus.SUBMITTED, Side.BUY, "A1"))
    strategy.handle_event(ctx, order(OrderStatus.SUBMITTED, Side.BUY, "A2"))
    strategy.handle_event(ctx, order(OrderStatus.CANCELLED, Side.BUY, "A1"))

    assert gauge.calls == [("set", buy_labels, 1), ("set", buy_labels, 2), ("set", buy_labels, 1)]


@pytest.mark.parametrize("trigger", ["fill", "cancelled"])
def test_an_event_without_an_order_id_never_clears_inflight_orders(trigger):
    strategy = make_strategy()
    ctx = make_ctx()
    strategy.handle_event(ctx, order(OrderStatus.SUBMITTED, Side.BUY, "A1"))
    strategy.handle_event(ctx, order(OrderStatus.SUBMITTED, Side.BUY, "A2"))

    if trigger == "fill":
        strategy.handle_event(ctx, fill(Side.BUY, order_id=""))
    else:
        strategy.handle_event(ctx, order(OrderStatus.CANCELLED, Side.BUY, ""))

    assert strategy._inflight_buy_oids[SYMBOL] == {"A1", "A2"}


@pytest.mark.parametrize(
    ("terminal_id", "expected_remaining"),
    [("AAA-0001", {"BBB"}), ("AA", {"BBB"}), ("AAA", {"BBB"}), ("CCC", {"AAA", "BBB"})],
)
def test_terminal_order_ids_match_inflight_by_exact_or_prefix_only(terminal_id, expected_remaining):
    strategy = make_strategy()
    ctx = make_ctx()
    strategy.handle_event(ctx, order(OrderStatus.SUBMITTED, Side.BUY, "AAA"))
    strategy.handle_event(ctx, order(OrderStatus.SUBMITTED, Side.BUY, "BBB"))

    strategy.handle_event(ctx, fill(Side.BUY, order_id=terminal_id))

    assert strategy._inflight_buy_oids[SYMBOL] == expected_remaining


def test_gate_and_pending_metrics_publish_values_and_only_new_gate_deltas():
    strategy = make_strategy()
    pending = RecordingMetric()
    gate = RecordingMetric()
    strategy._metric_pending_qty = pending
    strategy._metric_gate_blocked = gate
    strategy._pending_buy[SYMBOL] = 2
    strategy._pending_sell[SYMBOL] = 1
    strategy._spread_blocked = 3
    strategy._pe_blocked = 2

    strategy._publish_gate_and_pending_metrics(SYMBOL)

    assert pending.calls == [
        ("set", {"strategy": "r47_maker", "symbol": SYMBOL, "side": "BUY"}, 2),
        ("set", {"strategy": "r47_maker", "symbol": SYMBOL, "side": "SELL"}, 1),
    ]
    assert gate.calls == [
        ("inc", {"strategy": "r47_maker", "gate": "spread"}, 3),
        ("inc", {"strategy": "r47_maker", "gate": "pe"}, 2),
    ]

    strategy._publish_gate_and_pending_metrics(SYMBOL)
    assert len(gate.calls) == 2

    strategy._spread_blocked = 5
    strategy._toxicity_blocked = 1
    strategy._publish_gate_and_pending_metrics(SYMBOL)
    assert gate.calls[2:] == [
        ("inc", {"strategy": "r47_maker", "gate": "spread"}, 2),
        ("inc", {"strategy": "r47_maker", "gate": "toxicity"}, 1),
    ]


@pytest.mark.parametrize(("with_pending", "with_gate"), [(False, False), (True, False), (False, True)])
def test_gate_and_pending_metrics_publish_only_the_configured_metrics(with_pending, with_gate):
    strategy = make_strategy()
    pending = RecordingMetric()
    gate = RecordingMetric()
    strategy._metric_pending_qty = pending if with_pending else None
    strategy._metric_gate_blocked = gate if with_gate else None
    strategy._spread_blocked = 4

    strategy._publish_gate_and_pending_metrics(SYMBOL)

    assert len(pending.calls) == (2 if with_pending else 0)
    assert gate.calls == ([("inc", {"strategy": "r47_maker", "gate": "spread"}, 4)] if with_gate else [])
    assert strategy._gate_blocked_published == ({"spread": 4} if with_gate else {})
