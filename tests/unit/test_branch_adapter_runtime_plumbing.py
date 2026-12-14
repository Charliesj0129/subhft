"""Branch tests for OrderAdapter runtime plumbing: run loop exit, broker thread start,
HALT drain refusal logging, custom-field tokens, pending-fill index and order-id map.
"""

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
from hft_platform.order import adapter as adapter_mod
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


import threading


class _ThreadlessThreading:
    class Thread:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    def __getattr__(self, name: str) -> Any:
        return getattr(threading, name)


class _AlwaysTakenMap(dict):
    def __contains__(self, key: object) -> bool:
        return True


@pytest.mark.asyncio
async def test_run_exits_and_flushes_shadow_sink_when_worker_task_is_already_cleared(adapter):
    saved: list[asyncio.Task] = []

    async def _forever() -> None:
        await asyncio.Event().wait()

    class _EndingQueue:
        async def get(self) -> None:
            saved.append(adapter._api_worker_task)
            adapter._api_worker_task = None
            adapter.running = False
            raise asyncio.TimeoutError

    adapter._api_worker = _forever
    adapter.order_queue = _EndingQueue()
    adapter.shadow_sink = MagicMock()

    await adapter.run()

    assert adapter.running is False
    assert adapter._api_worker_task is None
    adapter.shadow_sink.flush.assert_called_once_with()
    saved[0].cancel()
    with pytest.raises(asyncio.CancelledError):
        await saved[0]


@pytest.mark.asyncio
async def test_run_cancels_worker_task_and_flushes_shadow_sink_on_stop(adapter):
    async def _forever() -> None:
        await asyncio.Event().wait()

    class _StoppingQueue:
        async def get(self) -> None:
            adapter.running = False
            raise asyncio.TimeoutError

    adapter._api_worker = _forever
    adapter.order_queue = _StoppingQueue()
    adapter.shadow_sink = MagicMock()

    await adapter.run()

    assert adapter._api_worker_task is None
    adapter.shadow_sink.flush.assert_called_once_with()


@pytest.mark.asyncio
async def test_run_blocking_call_thread_start_failure_abandons_tracked_call(adapter, monkeypatch):
    monkeypatch.setattr(adapter_mod, "threading", _ThreadlessThreading())
    adapter.metrics.order_broker_inflight.set.reset_mock()

    with pytest.raises(RuntimeError, match="can't start new thread"):
        await adapter._run_blocking_call(lambda: 1, _track_broker=True)

    assert adapter._broker_stall.inflight() == 0
    adapter.metrics.order_broker_inflight.set.assert_called_with(0)


@pytest.mark.asyncio
async def test_run_blocking_call_thread_start_failure_untracked_call_publishes_nothing(adapter, monkeypatch):
    monkeypatch.setattr(adapter_mod, "threading", _ThreadlessThreading())
    adapter.metrics.order_broker_inflight.set.reset_mock()

    with pytest.raises(RuntimeError, match="can't start new thread"):
        await adapter._run_blocking_call(lambda: 1)

    assert adapter._broker_stall.inflight() == 0
    adapter.metrics.order_broker_inflight.set.assert_not_called()


@pytest.mark.asyncio
async def test_drain_and_cancel_logs_refused_safety_command(adapter, monkeypatch):
    fake_logger = MagicMock()
    monkeypatch.setattr(adapter_mod, "logger", fake_logger)
    cancel = _cmd(_intent(intent_id=9, intent_type=IntentType.CANCEL, target_order_id="s1:1"), cmd_id=9)
    adapter.execute = AsyncMock(return_value=False)
    adapter.order_queue.put_nowait(cancel)

    await adapter.drain_and_cancel(timeout_s=1.0)
    await asyncio.gather(*list(adapter._background_tasks))

    adapter.execute.assert_awaited_once_with(cancel)
    fake_logger.error.assert_any_call("order_drain_safety_cmd_refused", cmd_id=9)


@pytest.mark.asyncio
async def test_drain_and_cancel_does_not_log_refusal_for_accepted_safety_command(adapter, monkeypatch):
    fake_logger = MagicMock()
    monkeypatch.setattr(adapter_mod, "logger", fake_logger)
    cancel = _cmd(_intent(intent_id=9, intent_type=IntentType.CANCEL, target_order_id="s1:1"), cmd_id=9)
    adapter.execute = AsyncMock(return_value=True)
    adapter.order_queue.put_nowait(cancel)

    await adapter.drain_and_cancel(timeout_s=1.0)
    await asyncio.gather(*list(adapter._background_tasks))

    adapter.execute.assert_awaited_once_with(cancel)
    refused = [c for c in fake_logger.error.call_args_list if c.args and c.args[0] == "order_drain_safety_cmd_refused"]
    assert refused == []


def test_next_custom_field_token_skips_a_token_already_mapped(adapter):
    adapter.order_id_map = {"000000": "s1:1"}

    token = adapter._next_custom_field_token()

    assert token == "000001"
    assert adapter._custom_field_counter == 2


def test_next_custom_field_token_falls_back_to_monotonic_token_when_every_candidate_is_taken(adapter):
    adapter.order_id_map = _AlwaysTakenMap()

    token = adapter._next_custom_field_token()

    assert len(token) == 6
    assert int(token, 16) <= 0xFFFFFF
    assert token == token.upper()
    assert adapter._custom_field_counter == 17


@pytest.mark.asyncio
async def test_register_pending_fill_twice_for_same_order_lists_it_once(adapter):
    adapter._maybe_persist_order_id_map = MagicMock()

    await adapter._register_pending_fill("s1:1", "TMFL6", Side.BUY, "ABCDEF")
    first_stamp = adapter._pending_fill_registered_at["s1:1"]
    await adapter._register_pending_fill("s1:1", "TMFL6", Side.BUY, "ABCDEF")

    assert adapter._pending_fill_index == {"TMFL6:BUY": ["s1:1"]}
    assert adapter.order_id_map["ABCDEF"] == "s1:1"
    assert adapter._pending_fill_registered_at["s1:1"] >= first_stamp


def test_remove_pending_fill_leaves_other_orders_and_drops_emptied_keys(adapter):
    adapter._pending_fill_index = {
        "TMFL6:BUY": ["s1:2", "s1:1"],
        "TMFL6:SELL": ["s1:1"],
        "2330:BUY": ["s9:9"],
    }
    adapter._pending_fill_registered_at = {"s1:1": 1.0, "s1:2": 2.0, "s9:9": 3.0}

    adapter._remove_pending_fill("s1:1")

    assert adapter._pending_fill_index == {"TMFL6:BUY": ["s1:2"], "2330:BUY": ["s9:9"]}
    assert adapter._pending_fill_registered_at == {"s1:2": 2.0, "s9:9": 3.0}


@pytest.mark.asyncio
async def test_register_broker_ids_eviction_protects_orders_with_pending_fills(adapter):
    adapter._maybe_persist_order_id_map = MagicMock()
    adapter._order_id_map_max_size = 3
    adapter.order_id_map = {"A": "s1:1", "B": "s1:2", "C": "s1:3"}
    adapter._pending_fill_registered_at = {"s1:1": time.monotonic()}

    registered = await adapter._register_broker_ids("s1:9", {"seq_no": "Z1"})

    assert registered is True
    assert adapter.order_id_map["A"] == "s1:1"
    assert "B" not in adapter.order_id_map
    assert adapter.order_id_map["C"] == "s1:3"
    assert adapter.order_id_map["Z1"] == "s1:9"
    adapter._maybe_persist_order_id_map.assert_called_once_with()


@pytest.mark.asyncio
async def test_register_broker_ids_already_mapped_to_order_changes_nothing(adapter):
    adapter._maybe_persist_order_id_map = MagicMock()
    adapter.order_id_map = {"S1": "s1:9"}
    adapter._set_order_id_mapping = MagicMock()

    registered = await adapter._register_broker_ids("s1:9", {"seq_no": "S1"})

    assert registered is True
    adapter._set_order_id_mapping.assert_not_called()
    adapter._maybe_persist_order_id_map.assert_not_called()


@pytest.mark.asyncio
async def test_register_broker_ids_trade_without_ids_registers_nothing(adapter):
    adapter._maybe_persist_order_id_map = MagicMock()

    registered = await adapter._register_broker_ids("s1:9", {"status": {}})

    assert registered is False
    assert adapter.order_id_map == {}


def test_mark_order_id_terminal_stamps_tokens_that_had_no_metadata(adapter):
    adapter.order_id_map = {"B1": "s1:1", "B2": "s1:1", "B3": "s1:2"}
    adapter._order_id_meta = {"B2": (111, "live")}

    marked = adapter._mark_order_id_terminal("s1:1")

    meta = adapter._get_order_id_meta()
    assert marked == 2
    assert meta["B1"][1] == "terminal"
    assert meta["B1"][0] > 0
    assert meta["B2"] == (111, "terminal")
    assert "B3" not in meta
