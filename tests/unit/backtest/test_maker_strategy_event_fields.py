"""ADR-011: what ``MakerEngine`` hands a strategy, which Gate A checks a maker manifest against.

The engine calls ``on_tick`` for quote events only. Trades are matched against resting orders by
the fill model and never reach the strategy, so a strategy cannot read a trade price or volume.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from research.backtest.cost_models import CostModel
from research.backtest.fill_models import QueuePosition
from research.backtest.maker_engine import STRATEGY_EVENT_FIELDS, Hold, MakerEngine, TickData

_SCALE = 1_000_000


@dataclass
class _ZeroCost(CostModel):
    label: str = "zero"

    def apply(self, gross: float, n_fills: int) -> float:
        return gross


class _NeverFills:
    label = "never"

    def post_quote(self, side: str, price: int, queue_ahead: int) -> QueuePosition:
        return QueuePosition(side=side, price=price, queue_ahead=0)

    def check_fills(self, orders: Any, trade_price: int, trade_volume: int) -> bool:
        return False


class _Recorder:
    def __init__(self) -> None:
        self.seen: list[TickData] = []

    def on_tick(self, tick: TickData) -> list[Any]:
        self.seen.append(tick)
        return [Hold()]

    def on_fill(self, side: str, price: int, mid_price: float) -> None:
        return None


class _Source:
    _host, _port = "fake", 0

    def __init__(self, events: list[TickData]) -> None:
        self._events = events

    def health_check(self) -> None:
        return None

    def available_dates(self, symbol: str) -> list[str]:
        return ["2026-05-05"]

    def load_day(self, symbol: str, date: str) -> list[TickData]:
        return list(self._events)


def _quote(ts: int, bid: int, ask: int) -> TickData:
    return TickData(ts, bid * _SCALE, ask * _SCALE, 5, 5, 0, 0, False, _SCALE)


def _trade(ts: int, price: int, volume: int) -> TickData:
    return TickData(ts, 0, 0, 0, 0, price * _SCALE, volume, True, _SCALE)


def test_engine_hands_a_strategy_quote_events_only() -> None:
    events = [_quote(1, 100, 101), _trade(2, 100, 3), _quote(3, 100, 102), _trade(4, 102, 7), _quote(5, 101, 102)]
    strategy = _Recorder()
    engine = MakerEngine(fill_model=_NeverFills(), cost_model=_ZeroCost(), ck_source=_Source(events))  # type: ignore[arg-type]

    engine.run(strategy=strategy, instrument="TEST", dates=["2026-05-05"], pipeline_mode="strict")  # type: ignore[arg-type]

    assert [tick.exch_ts for tick in strategy.seen] == [1, 3, 5]
    assert all(not tick.is_trade and tick.trade_price == 0 and tick.trade_volume == 0 for tick in strategy.seen)


def test_strategy_event_fields_are_readable_on_an_event_and_leave_the_trade_fields_out() -> None:
    tick = _quote(1, 100, 102)
    values = {name: getattr(tick, name) for name in STRATEGY_EVENT_FIELDS}
    assert values["spread_pts"] == 2
    assert values["mid_price"] == 101.0
    assert set(STRATEGY_EVENT_FIELDS).isdisjoint({"trade_price", "trade_volume", "is_trade"})
