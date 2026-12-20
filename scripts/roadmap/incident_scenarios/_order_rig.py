"""Order adapter plus maker strategy wiring shared by the pending-slot scenarios.

The adapter, circuit breaker, rejection sink and the R47 maker's pending counters are the
real platform classes. Only what is outside the process is replaced: metrics, the dead
letter store, price codecs and the broker client, whose place_order raises the recorded
SDK errors.
"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from hft_platform.contracts.strategy import IntentType, OrderCommand, OrderIntent, RiskFeedback, Side
from hft_platform.core import timebase
from hft_platform.events import LOBStatsEvent
from hft_platform.order.adapter import OrderAdapter
from hft_platform.risk.storm_guard import StormGuardState
from hft_platform.strategies.r47_maker import R47MakerStrategy
from hft_platform.strategy.base import StrategyContext

STRATEGY_ID = "R47_MAKER_TMF"
INFRASTRUCTURE_TARGETS = (
    "MetricsRegistry",
    "LatencyRecorder",
    "SymbolMetadata",
    "PriceCodec",
    "SymbolMetadataPriceScaleProvider",
    "get_dlq",
)


@contextlib.contextmanager
def patched_infrastructure():
    with contextlib.ExitStack() as stack:
        mocks = {name: stack.enter_context(patch(f"hft_platform.order.adapter.{name}")) for name in INFRASTRUCTURE_TARGETS}
        mocks["MetricsRegistry"].get.return_value = MagicMock()
        mocks["LatencyRecorder"].get.return_value = MagicMock()
        mocks["get_dlq"].return_value = MagicMock()
        yield


def order_config(directory: Path, breaker_threshold: int) -> str:
    path = directory / "order.yaml"
    path.write_text(
        "rate_limits:\n  shioaji_soft_cap: 180\n  shioaji_hard_cap: 250\n  window_seconds: 10\n"
        f"circuit_breaker:\n  threshold: {breaker_threshold}\n  timeout_seconds: 60\n",
        encoding="utf-8",
    )
    return str(path)


def build_adapter(config_path: str, place_order) -> tuple[OrderAdapter, asyncio.Queue]:
    client = MagicMock()
    client.get_exchange = MagicMock(return_value="TAIFEX")
    client.place_order = place_order
    client.mode = "simulation"
    client.activate_ca = False
    adapter = OrderAdapter(config_path=config_path, order_queue=asyncio.Queue(maxsize=128), broker_client=client)
    codec = MagicMock()
    codec.encode_side.side_effect = lambda side: "Buy" if side == Side.BUY else "Sell"
    codec.encode_tif.return_value = "ROD"
    codec.encode_price_type.return_value = "LMT"
    adapter._broker_codec = codec
    adapter._dlq = MagicMock()
    adapter._dlq.add = AsyncMock()
    adapter._api_timeout_s = 2.0
    sink: asyncio.Queue = asyncio.Queue(maxsize=256)
    adapter.set_rejection_sink(sink)
    return adapter, sink


class IntentSource:
    """Strategy context that builds real OrderIntent objects, numbered as the runner does."""

    def __init__(self) -> None:
        self.next_id = 0

    def factory(self, **kwargs) -> OrderIntent:
        self.next_id += 1
        return OrderIntent(
            intent_id=self.next_id,
            strategy_id=kwargs["strategy_id"],
            symbol=kwargs["symbol"],
            price=kwargs["price"],
            qty=kwargs["qty"],
            side=kwargs["side"],
            intent_type=kwargs["intent_type"],
            tif=kwargs["tif"],
        )

    def context(self) -> StrategyContext:
        return StrategyContext(
            positions={},
            strategy_id=STRATEGY_ID,
            intent_factory=lambda *args, **kwargs: self.factory(**kwargs),
            price_scaler=lambda _symbol, price: int(price),
        )


def build_maker(max_pos: int, spread_threshold_pts: int = 5) -> R47MakerStrategy:
    return R47MakerStrategy(
        strategy_id=STRATEGY_ID, spread_threshold_pts=spread_threshold_pts, quote_cooldown_ms=0, max_pos=max_pos
    )


def book(symbol: str, bid: int, ask: int) -> LOBStatsEvent:
    return LOBStatsEvent(symbol=symbol, ts=1, imbalance=0.0, best_bid=bid, best_ask=ask, bid_depth=1, ask_depth=1)


def command(intent: OrderIntent) -> OrderCommand:
    return OrderCommand(
        cmd_id=intent.intent_id,
        intent=intent,
        deadline_ns=timebase.now_ns() + 5_000_000_000,
        storm_guard_state=StormGuardState.NORMAL,
    )


def drain(sink: asyncio.Queue) -> list[RiskFeedback]:
    out: list[RiskFeedback] = []
    while not sink.empty():
        out.append(sink.get_nowait())
    return out


def new_intents(intents: list[OrderIntent]) -> list[OrderIntent]:
    return [intent for intent in intents if intent.intent_type == IntentType.NEW]

