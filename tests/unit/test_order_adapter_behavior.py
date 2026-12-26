import asyncio
import time
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderCommand, OrderIntent, Side
from hft_platform.order.adapter import OrderAdapter


class _StubCodec:
    def encode_side(self, side: Any) -> str:
        return "Buy"

    def encode_tif(self, tif: Any) -> str:
        return "ROD"

    def encode_price_type(self, price_type: Any) -> str:
        return "LMT"


class _Meta:
    def __init__(self, scale: int):
        self._scale = scale

    def price_scale(self, symbol: str) -> int:
        return self._scale


def _intent(intent_type, **overrides):
    base = dict(
        intent_id=1,
        strategy_id="strat",
        symbol="AAA",
        side=Side.BUY,
        price=10000,
        qty=1,
        intent_type=intent_type,
        tif=TIF.LIMIT,
        target_order_id=None,
    )
    base.update(overrides)
    return OrderIntent(**base)


def _cmd(intent):
    return OrderCommand(cmd_id=1, intent=intent, deadline_ns=time.time_ns() + 1_000_000_000, storm_guard_state=0)


@patch("hft_platform.order.adapter.OrderAdapter.load_config")
def test_cancel_and_amend_paths(mock_load):
    queue = asyncio.Queue()
    client = MagicMock()
    adapter = OrderAdapter("config/dummy.yaml", queue, client)
    adapter.metadata = _Meta(scale=100)

    trade = {"id": "T1"}
    adapter.live_orders["strat:10"] = trade

    cancel_intent = _intent(IntentType.CANCEL, target_order_id=10)
    asyncio.run(adapter._dispatch_to_api(_cmd(cancel_intent)))
    client.cancel_order.assert_called_with(trade)

    amend_intent = _intent(IntentType.AMEND, target_order_id=10, price=12300)
    asyncio.run(adapter._dispatch_to_api(_cmd(amend_intent)))
    client.update_order.assert_called_with(trade, price=123.0)


@patch("hft_platform.order.adapter.OrderAdapter.load_config")
def test_cancel_and_amend_use_broker_id_map(mock_load):
    queue = asyncio.Queue()
    client = MagicMock()
    adapter = OrderAdapter("config/dummy.yaml", queue, client)
    adapter.metadata = _Meta(scale=100)

    trade = {"id": "T1"}
    adapter.live_orders["strat:10"] = trade
    adapter.order_id_map["O10"] = "strat:10"

    cancel_intent = _intent(IntentType.CANCEL, target_order_id="O10")
    asyncio.run(adapter._dispatch_to_api(_cmd(cancel_intent)))
    client.cancel_order.assert_called_with(trade)

    amend_intent = _intent(IntentType.AMEND, target_order_id="O10", price=12300)
    asyncio.run(adapter._dispatch_to_api(_cmd(amend_intent)))
    client.update_order.assert_called_with(trade, price=123.0)


@patch("hft_platform.order.adapter.OrderAdapter.load_config")
def test_rate_limit_hard_stops(mock_load):
    queue = asyncio.Queue()
    client = MagicMock()
    adapter = OrderAdapter("config/dummy.yaml", queue, client)
    adapter.rate_limiter.update(hard_cap=2, window_s=10)

    now = time.time()
    adapter.rate_limiter.rate_window.append(now)
    adapter.rate_limiter.rate_window.append(now)

    assert adapter.check_rate_limit() is False


@patch("hft_platform.order.adapter.OrderAdapter.load_config")
def test_circuit_breaker_blocks(mock_load):
    queue = asyncio.Queue()
    client = MagicMock()
    client.get_exchange.return_value = "TSE"
    client.place_order.side_effect = RuntimeError("boom")

    adapter = OrderAdapter("config/dummy.yaml", queue, client, broker_codec=_StubCodec())
    adapter.circuit_breaker.threshold = 2
    adapter.circuit_breaker.timeout_s = 60
    adapter.metadata = _Meta(scale=100)

    intent = _intent(IntentType.NEW)
    asyncio.run(adapter._dispatch_to_api(_cmd(intent)))
    asyncio.run(adapter._dispatch_to_api(_cmd(intent)))

    assert adapter.circuit_breaker.open_until > time.monotonic()

    asyncio.run(adapter.execute(_cmd(intent)))
    assert client.place_order.call_count == 2


@pytest.mark.parametrize(
    "mapping",
    [
        {"strategy_id": "strat", "intent_id": 11},
        ("strat", 11),
        ["strat", 11],
        "strat:11",
    ],
)
@pytest.mark.asyncio
@patch("hft_platform.order.adapter.OrderAdapter.load_config")
async def test_terminal_cleanup_resolves_mapping_shapes(mock_load, mapping):
    queue = asyncio.Queue()
    client = MagicMock()
    adapter = OrderAdapter("config/dummy.yaml", queue, client)

    adapter.live_orders["strat:11"] = {"id": "T11"}
    adapter.order_id_map["O11"] = mapping

    await adapter.on_terminal_state("strat", "O11")
    assert "strat:11" not in adapter.live_orders


@pytest.mark.asyncio
@patch("hft_platform.order.adapter.OrderAdapter.load_config")
async def test_api_worker_coalesces_new(mock_load):
    queue = asyncio.Queue()
    client = MagicMock()
    client.get_exchange.return_value = "TSE"
    client.place_order.return_value = {"id": "T1"}

    adapter = OrderAdapter("config/dummy.yaml", queue, client, broker_codec=_StubCodec())
    adapter.metadata = _Meta(scale=100)
    adapter.running = True

    worker = asyncio.create_task(adapter._api_worker())

    intent1 = _intent(IntentType.NEW, intent_id=1, price=10000)
    intent2 = _intent(IntentType.NEW, intent_id=2, price=11000)
    await adapter._enqueue_api(_cmd(intent1))
    await adapter._enqueue_api(_cmd(intent2))

    async with asyncio.timeout(30):
        while client.place_order.call_count < 2:
            await asyncio.sleep(0.001)

    adapter.running = False
    worker.cancel()

    # X-C2 fix: distinct intent_ids no longer coalesce, so both orders execute
    assert client.place_order.call_count == 2
