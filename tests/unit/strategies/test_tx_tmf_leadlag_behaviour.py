"""Behavioural tests for TxTmfLeadLagStrategy guards, fallbacks and order-event routing."""

from __future__ import annotations

import itertools

import pytest

from hft_platform.contracts.execution import FillEvent, OrderEvent, OrderStatus
from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.events import LOBStatsEvent, MetaData, TickEvent
from hft_platform.strategies.tx_tmf_leadlag import TxTmfLeadLagStrategy, _OpenPosition
from hft_platform.strategy.base import StrategyContext

SEC = 1_000_000_000
BASE_NS = (1 * 3600 + 30 * 60) * SEC
PTS = 10_000
TRADE = "TMFD6"
SIGNAL = "TXFD6"


def make_ctx(book: dict, strategy_id: str = "tx_tmf_leadlag") -> StrategyContext:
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
        lob_l1_source=lambda symbol: book.get(symbol),
    )


def l1(bid_pts: float, ask_pts: float) -> tuple:
    bid = int(bid_pts * PTS)
    ask = int(ask_pts * PTS)
    return (BASE_NS, bid, ask, bid + ask, ask - bid, 10, 10)


def make_strategy(**overrides) -> TxTmfLeadLagStrategy:
    params = {
        "session_start_sec": 0,
        "session_end_sec": 86400,
        "dvol_threshold": 20,
        "sl_pts": 100,
        "max_hold_ns": 900 * SEC,
        "max_position_lots": 3,
        "cooldown_ns": 0,
    }
    params.update(overrides)
    return TxTmfLeadLagStrategy(**params)


def tick(symbol: str, ts: int, price_pts: float, total_volume: int = 0, volume: int = 1) -> TickEvent:
    return TickEvent(
        meta=MetaData(seq=1, source_ts=ts, local_ts=ts),
        symbol=symbol,
        price=int(price_pts * PTS),
        volume=volume,
        total_volume=total_volume,
    )


def stats(ts: int, bid_pts: float, ask_pts: float) -> LOBStatsEvent:
    bid = int(bid_pts * PTS)
    ask = int(ask_pts * PTS)
    return LOBStatsEvent(
        symbol=TRADE,
        ts=ts,
        imbalance=0.0,
        best_bid=bid,
        best_ask=ask,
        bid_depth=10,
        ask_depth=10,
    )


def fill(side: Side, price_pts: float, order_id: str = "f-1", match_ts_ns: int = BASE_NS) -> FillEvent:
    return FillEvent(
        fill_id=f"fill-{order_id}",
        account_id="acct",
        order_id=order_id,
        strategy_id="tx_tmf_leadlag",
        symbol=TRADE,
        side=side,
        qty=1,
        price=int(price_pts * PTS),
        fee=0,
        tax=0,
        ingest_ts_ns=0,
        match_ts_ns=match_ts_ns,
    )


def order(status: OrderStatus, side: Side, order_id: str, filled_qty: int = 0) -> OrderEvent:
    return OrderEvent(
        order_id=order_id,
        strategy_id="tx_tmf_leadlag",
        symbol=TRADE,
        status=status,
        submitted_qty=1,
        filled_qty=filled_qty,
        remaining_qty=1 - filled_qty,
        price=5_000 * PTS,
        side=side,
        ingest_ts_ns=0,
        broker_ts_ns=0,
    )


def open_long(strategy: TxTmfLeadLagStrategy, ctx: StrategyContext, entry_pts: float = 5_001) -> _OpenPosition:
    strategy.handle_event(ctx, tick(SIGNAL, BASE_NS, 20_000, total_volume=100))
    entries = strategy.handle_event(ctx, tick(SIGNAL, BASE_NS + SEC, 20_010, total_volume=125))
    assert [(i.side, i.tif) for i in entries] == [(Side.BUY, TIF.IOC)]
    strategy.handle_event(ctx, fill(Side.BUY, entry_pts, match_ts_ns=BASE_NS + SEC))
    assert len(strategy._positions_open) == 1
    return strategy._positions_open[0]


def open_long_with_resting_exit(strategy: TxTmfLeadLagStrategy, ctx: StrategyContext) -> _OpenPosition:
    position = open_long(strategy, ctx)
    forced = strategy.handle_event(ctx, tick(TRADE, BASE_NS + 1_000 * SEC, 5_001))
    assert [i.intent_type for i in forced] == [IntentType.FORCE_FLAT]
    strategy.handle_event(ctx, order(OrderStatus.SUBMITTED, Side.SELL, "ex-1"))
    assert position.exit_order_id == "ex-1"
    return position


def test_on_tick_ignores_symbols_that_are_neither_signal_nor_trade():
    strategy = make_strategy()
    strategy.ctx = make_ctx({TRADE: l1(4_999, 5_001)})
    strategy.on_tick(tick("OTHER", BASE_NS, 20_000, total_volume=500))
    assert strategy._last_tx_vol == 0
    assert strategy._last_tx_price == 0
    assert strategy._tx_day == 0
    assert strategy._generated_intents == []


def test_tmf_tick_with_empty_bid_marks_at_mid_and_cancels_the_resting_exit():
    book = {TRADE: l1(4_999, 5_001)}
    ctx = make_ctx(book)
    strategy = make_strategy()
    position = open_long_with_resting_exit(strategy, ctx)

    book[TRADE] = l1(0, 5_000)
    intents = strategy.handle_event(ctx, tick(TRADE, BASE_NS + 1_001 * SEC, 5_000))

    assert [(i.intent_type, i.target_order_id, i.symbol) for i in intents] == [(IntentType.CANCEL, "ex-1", TRADE)]
    assert position.pending_force_close is True
    assert position.exit_order_id == ""
    assert position.awaiting_exit is False


def test_tmf_tick_with_no_usable_mark_leaves_the_resting_exit_alone():
    book = {TRADE: l1(4_999, 5_001)}
    ctx = make_ctx(book)
    strategy = make_strategy()
    position = open_long_with_resting_exit(strategy, ctx)

    book[TRADE] = (BASE_NS, 0, 1, 1, 1, 10, 10)
    intents = strategy.handle_event(ctx, tick(TRADE, BASE_NS + 1_001 * SEC, 5_000))

    assert intents == []
    assert position.exit_order_id == "ex-1"
    assert position.pending_force_close is False


def test_stats_force_close_emits_one_flat_intent_then_waits():
    book = {TRADE: l1(4_999, 5_001)}
    ctx = make_ctx(book)
    strategy = make_strategy()
    position = open_long(strategy, ctx)

    first = strategy.handle_event(ctx, stats(BASE_NS + 1_000 * SEC, 4_999, 5_001))
    second = strategy.handle_event(ctx, stats(BASE_NS + 1_001 * SEC, 4_999, 5_001))

    assert [(i.intent_type, i.side, i.price, i.tif) for i in first] == [
        (IntentType.FORCE_FLAT, Side.SELL, 4_999 * PTS, TIF.IOC)
    ]
    assert second == []
    assert position.awaiting_exit is True
    assert position.aggressive_exit_inflight is True


def test_stats_skips_a_position_flagged_as_awaiting_exit():
    ctx = make_ctx({})
    strategy = make_strategy()
    position = _OpenPosition(entry_ts_ns=BASE_NS, entry_price=5_001 * PTS, direction=1)
    position.awaiting_exit = True
    position.exit_order_id = "ex-1"
    strategy._positions_open.append(position)

    intents = strategy.handle_event(ctx, stats(BASE_NS + 1_000 * SEC, 4_000, 4_002))

    assert intents == []
    assert position.exit_order_id == "ex-1"
    assert position.pending_force_close is False


def test_stats_skips_a_position_whose_entry_price_is_not_positive():
    ctx = make_ctx({})
    strategy = make_strategy()
    strategy._positions_open.append(_OpenPosition(entry_ts_ns=BASE_NS, entry_price=0, direction=1))

    intents = strategy.handle_event(ctx, stats(BASE_NS + 1_000 * SEC, 4_000, 4_002))

    assert intents == []
    assert strategy._positions_open[0].awaiting_exit is False
    assert strategy._positions_open[0].aggressive_exit_inflight is False


def test_awaiting_exit_order_that_fills_keeps_the_position_until_the_fill_event():
    ctx = make_ctx({TRADE: l1(4_999, 5_001)})
    strategy = make_strategy()
    position = open_long(strategy, ctx)
    strategy.handle_event(ctx, stats(BASE_NS + 1_000 * SEC, 4_999, 5_001))
    assert position.awaiting_exit is True

    strategy.handle_event(ctx, order(OrderStatus.FILLED, Side.SELL, "ord-9", filled_qty=1))

    assert strategy._positions_open == [position]
    assert position.awaiting_exit is True
    assert position.aggressive_exit_inflight is True
    assert position.pending_force_close is False

    strategy.handle_event(ctx, fill(Side.SELL, 4_999, order_id="ord-9", match_ts_ns=BASE_NS + 1_000 * SEC))
    assert strategy._positions_open == []


@pytest.mark.parametrize(
    ("status", "expect_open", "expect_exit_id", "expect_force"),
    [
        (OrderStatus.PARTIALLY_FILLED, True, "ex-1", False),
        (OrderStatus.CANCELLED, True, "", True),
        (OrderStatus.FAILED, True, "", True),
        (OrderStatus.FILLED, False, None, None),
    ],
)
def test_resting_exit_order_updates_route_to_the_owning_position(status, expect_open, expect_exit_id, expect_force):
    ctx = make_ctx({TRADE: l1(4_999, 5_001)})
    strategy = make_strategy()
    position = open_long_with_resting_exit(strategy, ctx)

    strategy.handle_event(ctx, order(status, Side.SELL, "ex-1", filled_qty=1 if status == OrderStatus.FILLED else 0))

    assert (position in strategy._positions_open) is expect_open
    if expect_open:
        assert position.exit_order_id == expect_exit_id
        assert position.pending_force_close is expect_force
        assert position.aggressive_exit_inflight is (not expect_force)
