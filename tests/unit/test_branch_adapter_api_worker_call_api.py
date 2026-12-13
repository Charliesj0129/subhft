"""Branch tests for OrderAdapter._api_worker coalescing/failure handling and _call_api retries."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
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


from hft_platform.order.adapter import _CANCEL_TIMED_OUT, _TimeoutCancelled


class _ScriptedClock:
    def __init__(self, values: list[float]) -> None:
        self._values = list(values)

    def monotonic(self) -> float:
        return self._values.pop(0) if len(self._values) > 1 else self._values[0]

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


def _worker_cmd(intent_id: int, intent_type: IntentType = IntentType.NEW, **extra: Any) -> OrderCommand:
    return _cmd(_intent(intent_id=intent_id, intent_type=intent_type, **extra), cmd_id=intent_id)


def _install_dispatch_recorder(adapter: OrderAdapter, expected: int) -> list[int]:
    dispatched: list[int] = []

    async def _fake_dispatch(cmd: OrderCommand) -> bool:
        dispatched.append(cmd.cmd_id)
        if len(dispatched) >= expected:
            adapter.running = False
        return True

    adapter._dispatch_to_api = _fake_dispatch
    return dispatched


@pytest.mark.asyncio
async def test_api_worker_urgent_cancel_breaks_coalesce_window_and_goes_first(adapter):
    adapter.running = True
    adapter._api_coalesce_window_s = 30.0
    dispatched = _install_dispatch_recorder(adapter, expected=2)
    adapter._api_queue.put_nowait(_worker_cmd(1))
    adapter._api_queue.put_nowait(_worker_cmd(2, IntentType.CANCEL, target_order_id="s1:0"))

    await asyncio.wait_for(adapter._api_worker(), timeout=3.0)

    assert dispatched == [2, 1]
    assert adapter._api_pending == {}


@pytest.mark.asyncio
async def test_api_worker_stops_coalescing_once_window_has_elapsed(adapter, monkeypatch):
    adapter.running = True
    adapter._api_coalesce_window_s = 0.05
    monkeypatch.setattr(adapter_mod, "time", _ScriptedClock([100.0, 100.001, 200.0]))
    dispatched = _install_dispatch_recorder(adapter, expected=2)
    adapter._api_queue.put_nowait(_worker_cmd(1))
    adapter._api_queue.put_nowait(_worker_cmd(2))
    adapter._api_queue.put_nowait(_worker_cmd(3))

    await asyncio.wait_for(adapter._api_worker(), timeout=3.0)

    assert dispatched == [1, 2]
    assert adapter._api_inflight == []
    assert adapter._api_queue.qsize() == 1


@pytest.mark.asyncio
async def test_api_worker_failure_while_coalescing_releases_staged_dedup_slots(adapter):
    adapter.running = True
    adapter._api_coalesce_window_s = 30.0
    adapter._dedup_store = MagicMock()
    adapter.strategy_cb_mgr = MagicMock()
    real_store = adapter._store_pending
    calls: list[int] = []

    def _store(cmd: OrderCommand) -> None:
        calls.append(cmd.cmd_id)
        if len(calls) == 2:
            adapter.running = False
            raise RuntimeError("coalesce store failed")
        real_store(cmd)

    adapter._store_pending = _store
    adapter._api_queue.put_nowait(_worker_cmd(1, idempotency_key="k-1"))
    adapter._api_queue.put_nowait(_worker_cmd(2, idempotency_key="k-2"))

    await asyncio.wait_for(adapter._api_worker(), timeout=3.0)

    adapter._dedup_store.release.assert_any_call("k-1")
    assert adapter._api_pending == {}
    adapter.strategy_cb_mgr.record_failure.assert_called_once_with("s1")
    assert adapter.circuit_breaker.failure_count == 1
    adapter.metrics.order_reject_total.inc.assert_called()


@pytest.mark.asyncio
async def test_api_worker_failure_before_dispatch_releases_inflight_dedup_slots(adapter):
    adapter.running = True
    adapter._api_coalesce_window_s = 0.0
    adapter._dedup_store = MagicMock()
    adapter.strategy_cb_mgr = MagicMock()
    dispatch = AsyncMock(return_value=True)
    adapter._dispatch_to_api = dispatch

    def _boom(strategy_id: str) -> bool:
        adapter.running = False
        raise RuntimeError("halt-exempt lookup failed")

    adapter._storm_guard = SimpleNamespace(state=StormGuardState.NORMAL, is_halt_exempt=_boom)
    adapter._api_queue.put_nowait(_worker_cmd(1, idempotency_key="k-1"))

    await asyncio.wait_for(adapter._api_worker(), timeout=3.0)

    dispatch.assert_not_awaited()
    adapter._dedup_store.release.assert_called_once_with("k-1")
    assert adapter._api_inflight == []
    assert adapter._api_pending == {}
    adapter.strategy_cb_mgr.record_failure.assert_called_once_with("s1")


@pytest.mark.asyncio
async def test_call_api_negative_retry_budget_makes_no_call_and_releases_semaphore(adapter):
    fn = MagicMock(return_value={"ok": True})
    free_before = adapter._api_semaphore._value

    result = await adapter._call_api("cancel_order", fn, max_retries=-1)

    assert result is None
    fn.assert_not_called()
    assert adapter._api_semaphore._value == free_before


@pytest.mark.asyncio
async def test_call_api_success_without_latency_recorder_returns_result(adapter):
    adapter.latency = None
    adapter._consecutive_session_errors = 4

    result = await adapter._call_api("cancel_order", lambda: {"ok": True})

    assert result == {"ok": True}
    assert adapter._consecutive_session_errors == 0
    assert adapter.circuit_breaker.failure_count == 0


@pytest.mark.asyncio
async def test_call_api_success_records_latency_and_end_to_end_time(adapter):
    adapter.latency = MagicMock()
    intent = _intent(strategy_id="r47", source_ts_ns=1)

    result = await adapter._call_api("cancel_order", lambda: {"ok": True}, intent=intent)

    assert result == {"ok": True}
    labels = [call.args[0] for call in adapter.latency.record.call_args_list]
    assert labels == ["api_cancel_order", "e2e_order"]


@pytest.mark.asyncio
async def test_call_api_cancelled_before_send_is_a_timeout_that_books_e2e_latency(adapter):
    adapter.latency = MagicMock()
    adapter._run_blocking_call = AsyncMock(side_effect=_TimeoutCancelled())
    intent = _intent(source_ts_ns=1)

    result = await adapter._call_api("place_order", MagicMock(), intent=intent)

    assert result is None
    adapter.metrics.order_outcome_unknown_total.labels.assert_called_with(op="place_order")
    adapter.metrics.order_reject_total.inc.assert_not_called()
    assert adapter.circuit_breaker.failure_count == 0
    assert adapter.get_phantom_candidates() == frozenset({"s1:1"})
    assert [call.args[0] for call in adapter.latency.record.call_args_list] == ["e2e_order"]


@pytest.mark.asyncio
async def test_call_api_amend_timeout_counts_as_broker_failure_and_registers_no_phantom(adapter):
    adapter._run_blocking_call = AsyncMock(side_effect=asyncio.TimeoutError())
    amend = _intent(intent_type=IntentType.AMEND, target_order_id="s1:0")

    result = await adapter._call_api("update_order", MagicMock(), intent=amend)

    assert result is None
    adapter.metrics.order_reject_total.inc.assert_called()
    assert adapter.circuit_breaker.failure_count == 1
    assert adapter.get_phantom_candidates() == frozenset()


@pytest.mark.asyncio
async def test_call_api_non_transient_failure_books_reject_breaker_and_e2e_latency(adapter):
    adapter.latency = MagicMock()
    adapter._run_blocking_call = AsyncMock(side_effect=ValueError("invalid contract"))
    intent = _intent(source_ts_ns=1)

    result = await adapter._call_api("cancel_order", MagicMock(), intent=intent)

    assert result is None
    assert adapter._run_blocking_call.await_count == 1
    adapter.metrics.order_reject_total.inc.assert_called()
    assert adapter.circuit_breaker.failure_count == 1
    assert [call.args[0] for call in adapter.latency.record.call_args_list] == ["e2e_order"]


@pytest.mark.asyncio
async def test_call_api_cancel_timeout_is_reported_not_retried(adapter):
    adapter._run_blocking_call = AsyncMock(side_effect=asyncio.TimeoutError())

    result = await adapter._call_api("cancel_order", MagicMock(), intent=_intent())

    assert result is _CANCEL_TIMED_OUT
    assert adapter._run_blocking_call.await_count == 1
