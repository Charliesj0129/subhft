"""Shared fixtures for the cascade and momentum bounce strategy tests."""

from __future__ import annotations

from hft_platform.contracts.execution import FillEvent, OrderEvent, OrderStatus
from hft_platform.contracts.execution import Side as ExecSide
from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.events import LOBStatsEvent
from hft_platform.strategy.base import StrategyContext

ONE_SEC = 1_000_000_000
START_NS = 5400 * ONE_SEC
JUMP_NS = START_NS + 20 * ONE_SEC
PTS = 10_000
SYMBOL = "TMFD6"


def px(points: int) -> int:
    return points * PTS


def stats(ts, points=33_000, best_bid=None, best_ask=None, mid_x2=None, spread=PTS) -> LOBStatsEvent:
    return LOBStatsEvent(
        symbol=SYMBOL,
        ts=ts,
        imbalance=0.0,
        best_bid=px(points) - 5_000 if best_bid is None else best_bid,
        best_ask=px(points) + 5_000 if best_ask is None else best_ask,
        bid_depth=10,
        ask_depth=10,
        mid_price_x2=points * 20_000 if mid_x2 is None else mid_x2,
        spread_scaled=spread,
    )


def make_ctx(position: int = 0) -> StrategyContext:
    counter = iter(range(1, 1000))

    def factory(**kwargs) -> OrderIntent:
        return OrderIntent(
            intent_id=next(counter),
            strategy_id="cascade_bounce",
            symbol=str(kwargs["symbol"]),
            intent_type=kwargs.get("intent_type", IntentType.NEW),
            side=kwargs["side"],
            price=int(kwargs["price"]),
            qty=int(kwargs["qty"]),
            tif=kwargs.get("tif", TIF.LIMIT),
            target_order_id=kwargs.get("target_order_id"),
        )

    return StrategyContext(
        positions={SYMBOL: position},
        strategy_id="cascade_bounce",
        intent_factory=factory,
        price_scaler=lambda symbol, price: int(price),
    )


def fill(side: Side, price: int, match_ts_ns: int = 0) -> FillEvent:
    return FillEvent(
        fill_id=f"fill-{side.name}-{price}",
        account_id="acct",
        order_id="o",
        strategy_id="cascade_bounce",
        symbol=SYMBOL,
        side=side,
        qty=1,
        price=price,
        fee=0,
        tax=0,
        ingest_ts_ns=0,
        match_ts_ns=match_ts_ns,
    )


def order(status: OrderStatus, side: Side, order_id: str = "exit-1", filled_qty: int | None = None) -> OrderEvent:
    if filled_qty is None:
        filled_qty = 1 if status == OrderStatus.FILLED else 0
    return OrderEvent(
        order_id=order_id,
        strategy_id="cascade_bounce",
        symbol=SYMBOL,
        status=status,
        submitted_qty=1,
        filled_qty=filled_qty,
        remaining_qty=0 if status in (OrderStatus.FILLED, OrderStatus.CANCELLED) else 1,
        price=px(33_000),
        side=ExecSide.BUY if side == Side.BUY else ExecSide.SELL,
        ingest_ts_ns=0,
        broker_ts_ns=0,
    )


def seed(cbs, ctx) -> None:
    for i in range(20):
        cbs.handle_event(ctx, stats(START_NS + i * ONE_SEC, points=33_000 + (1 if i % 2 else 0)))


def summary(intents):
    return [(i.intent_type, i.side, i.price, i.tif) for i in intents]
