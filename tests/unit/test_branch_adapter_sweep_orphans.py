"""Branch tests for OrderAdapter.sweep_stale_live_orders and _handle_dispatch_exception."""

from __future__ import annotations

import asyncio
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hft_platform.contracts.strategy import (
    IntentType,
    OrderCommand,
    OrderIntent,
    Side,
    StormGuardState,
)
from hft_platform.order.adapter import OrderAdapter


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    cfg = tmp_path / "order.yaml"
    cfg.write_text(
        "rate_limits:\n"
        "  shioaji_soft_cap: 180\n"
        "  shioaji_hard_cap: 250\n"
        "  window_seconds: 10\n"
        "circuit_breaker:\n"
        "  threshold: 5\n"
        "  timeout_seconds: 60\n"
    )
    monkeypatch.setenv("HFT_ORDER_MODE", "sim")
    monkeypatch.setenv("HFT_ORDER_ID_MAP_PERSIST_PATH", str(tmp_path / "oid_map.jsonl"))
    with (
        patch("hft_platform.order.adapter.MetricsRegistry") as registry,
        patch("hft_platform.order.adapter.LatencyRecorder") as latency,
        patch("hft_platform.order.adapter.SymbolMetadata"),
        patch("hft_platform.order.adapter.PriceCodec"),
        patch("hft_platform.order.adapter.SymbolMetadataPriceScaleProvider"),
        patch("hft_platform.order.adapter.get_dlq") as get_dlq,
    ):
        registry.get.return_value = MagicMock()
        latency.get.return_value = MagicMock()
        get_dlq.return_value = AsyncMock()
        client = MagicMock()
        client.place_order = MagicMock(return_value={"seq_no": "A1", "ord_no": "B2"})
        client.cancel_order = MagicMock(return_value={})
        client.update_order = MagicMock(return_value={})
        client.get_exchange = MagicMock(return_value="TSE")
        client.mode = "simulation"
        client.activate_ca = False
        yield OrderAdapter(config_path=str(cfg), order_queue=asyncio.Queue(maxsize=128), broker_client=client)


def _intent(
    intent_id: int = 1,
    strategy_id: str = "s1",
    symbol: str = "TMFL6",
    intent_type: IntentType = IntentType.NEW,
    side: Side = Side.BUY,
    qty: int = 1,
    price: int = 215_000_000,
    **extra: Any,
) -> OrderIntent:
    return OrderIntent(
        intent_id=intent_id,
        strategy_id=strategy_id,
        symbol=symbol,
        intent_type=intent_type,
        side=side,
        price=price,
        qty=qty,
        **extra,
    )


def _cmd(intent: OrderIntent, cmd_id: int = 1, created_ns: int = 0) -> OrderCommand:
    return OrderCommand(
        cmd_id=cmd_id,
        intent=intent,
        deadline_ns=2**62,
        storm_guard_state=StormGuardState.NORMAL,
        created_ns=created_ns,
    )


class _ShrinkOnSecondAcquire:
    def __init__(self, real: asyncio.Lock, on_second: Any) -> None:
        self._real = real
        self._on_second = on_second
        self._entries = 0

    async def __aenter__(self) -> "_ShrinkOnSecondAcquire":
        await self._real.acquire()
        self._entries += 1
        if self._entries == 2:
            self._on_second()
        return self

    async def __aexit__(self, *exc_info: Any) -> bool:
        self._real.release()
        return False


def _seed_live_orders(adapter: OrderAdapter, count: int) -> list[str]:
    keys = []
    base = time.monotonic()
    for idx in range(1, count + 1):
        key = f"s1:{idx}"
        adapter.live_orders[key] = {"seq_no": f"S{idx}"}
        adapter._live_orders_inserted_at[key] = base + idx
        keys.append(key)
    return keys


@pytest.mark.asyncio
async def test_sweep_orphan_pending_fill_keeps_unrelated_index_entries(adapter):
    now = time.monotonic()
    adapter._pending_fill_ttl_s = 10.0
    adapter._pending_fill_registered_at = {"s1:1": now - 100.0, "s1:2": now}
    adapter._pending_fill_index = {
        "TMFL6:BUY": ["s1:1", "s1:2"],
        "TMFL6:SELL": ["s1:1"],
        "2330:BUY": ["s9:9"],
    }

    evicted = await adapter.sweep_stale_live_orders()

    assert evicted == 0
    assert list(adapter._pending_fill_registered_at) == ["s1:2"]
    assert adapter._pending_fill_index == {"TMFL6:BUY": ["s1:2"], "2330:BUY": ["s9:9"]}
    adapter.metrics.pending_fill_expired_total.inc.assert_called_once_with(1)


@pytest.mark.asyncio
async def test_sweep_hard_cap_evicts_nothing_when_overflow_cleared_before_lock(adapter):
    keys = _seed_live_orders(adapter, 3)
    adapter._live_orders_max_size = 2
    adapter._live_orders_ttl_s = 10_000.0
    adapter.check_unconfirmed_cancels = AsyncMock(return_value=0)

    def _drop_newest() -> None:
        adapter.live_orders.pop(keys[2], None)
        adapter._live_orders_inserted_at.pop(keys[2], None)

    adapter._live_orders_lock = _ShrinkOnSecondAcquire(adapter._live_orders_lock, _drop_newest)

    evicted = await adapter.sweep_stale_live_orders()

    assert evicted == 0
    assert sorted(adapter.live_orders) == [keys[0], keys[1]]


@pytest.mark.asyncio
async def test_sweep_hard_cap_preserves_live_handles_when_still_over_capacity(adapter):
    keys = _seed_live_orders(adapter, 3)
    adapter._live_orders_max_size = 2
    adapter._live_orders_ttl_s = 10_000.0
    adapter.check_unconfirmed_cancels = AsyncMock(return_value=0)

    evicted = await adapter.sweep_stale_live_orders()

    assert evicted == 0
    assert sorted(adapter.live_orders) == keys
    assert sorted(adapter._live_orders_inserted_at) == keys


@pytest.mark.asyncio
async def test_sweep_hard_cap_keeps_orders_when_count_fell_below_cap_before_lock(adapter):
    keys = _seed_live_orders(adapter, 5)
    adapter._live_orders_max_size = 3
    adapter._live_orders_ttl_s = 10_000.0
    adapter.check_unconfirmed_cancels = AsyncMock(return_value=0)

    def _drop_three_newest() -> None:
        for key in keys[2:]:
            adapter.live_orders.pop(key, None)
            adapter._live_orders_inserted_at.pop(key, None)

    adapter._live_orders_lock = _ShrinkOnSecondAcquire(adapter._live_orders_lock, _drop_three_newest)

    evicted = await adapter.sweep_stale_live_orders()

    assert evicted == 0
    assert sorted(adapter.live_orders) == [keys[0], keys[1]]


@pytest.mark.asyncio
async def test_handle_dispatch_exception_evicts_stale_phantoms_when_over_capacity(adapter):
    adapter._phantom_order_max = 1
    stale_age = time.monotonic() - 7_200.0
    with adapter._phantom_lock:
        for intent_id in (1, 2):
            key = adapter._register_phantom(_intent(intent_id=intent_id))
            adapter._get_phantom_records()[key] = [
                rec._replace(monotonic_ts=stale_age) for rec in adapter._get_phantom_records()[key]
            ]

    await adapter._handle_dispatch_exception(intent=_intent(intent_id=3), cmd_id=3)

    assert adapter.get_phantom_candidates() == frozenset({"s1:3"})
    adapter.metrics.phantom_order_candidates_total.inc.assert_called_once_with()


@pytest.mark.asyncio
async def test_handle_dispatch_exception_keeps_phantoms_within_capacity(adapter):
    adapter._phantom_order_max = 10
    stale_age = time.monotonic() - 7_200.0
    with adapter._phantom_lock:
        key = adapter._register_phantom(_intent(intent_id=1))
        adapter._get_phantom_records()[key] = [
            rec._replace(monotonic_ts=stale_age) for rec in adapter._get_phantom_records()[key]
        ]

    await adapter._handle_dispatch_exception(intent=_intent(intent_id=2), cmd_id=2)

    assert adapter.get_phantom_candidates() == frozenset({"s1:1", "s1:2"})
