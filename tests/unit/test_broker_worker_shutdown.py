"""Shutdown order around the broker call pool: cancels attempted, NEW refused with an outcome, then logout.

``HFTSystem.stop_async`` (and the synchronous ``stop`` fallback) closes the order adapter's broker call pool after
order intake has stopped and the order drain has queued its cancels, and before any broker session is logged out.
The tests drive the real ``HFTSystem`` shutdown with a real ``OrderAdapter`` and a real ``BrokerCallPool``; only the
SDK client, the recorder and the other services are doubles. ``events`` is the shared timeline: a broker cancel
entering the SDK, the pool reporting closed, the order session logout.

A call queued but not yet started cannot be produced with live threads (the pool keeps one idle thread owed to every
admitted call), so the tests that need one start the pool's threads through a stand-in ``threading`` whose threads
never run, or run only the first.
"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from typing import Any, Callable
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hft_platform.order import broker_worker as broker_worker_mod
from hft_platform.order.adapter import OrderAdapter
from hft_platform.order.broker_worker import DEFAULT_CLOSE_TIMEOUT_NS, BrokerCallPool, BrokerPoolClosed, CloseReport
from hft_platform.risk.storm_guard import StormGuardState
from hft_platform.services import system as system_mod
from hft_platform.services.system import HFTSystem


class _Runner:
    def __init__(self) -> None:
        self.running = True

    async def run(self) -> None:
        await asyncio.sleep(0)


class _ExecutionGateway(_Runner):
    def stop(self) -> None:
        return None


class _StormGuard:
    def __init__(self) -> None:
        self.state = StormGuardState.NORMAL

    def update(self, **kwargs: Any) -> None:
        return None

    def trigger_halt(self, reason: str) -> None:
        self.state = StormGuardState.HALT


class _OrderClient:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def set_execution_callbacks(self, on_order: Any, on_deal: Any) -> None:
        return None

    def close(self, logout: bool = False) -> None:
        """Records the first logout only: ``stop_async`` closes each client, then ``_teardown_bootstrap`` closes it again."""
        if "logout" not in self.events:
            self.events.append("logout" if logout else "close")


class _InertThread:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    def start(self) -> None:
        return None


class _InertThreading:
    Thread = _InertThread

    def __getattr__(self, name: str) -> Any:
        return getattr(threading, name)


class _OneRealThreadThreading:
    """The first pool thread is real; every later one is counted by the pool but never runs."""

    def __init__(self) -> None:
        self.spawned = 0

    def Thread(self, *args: Any, **kwargs: Any) -> Any:
        self.spawned += 1
        if self.spawned == 1:
            return threading.Thread(*args, **kwargs)
        return _InertThread()

    def __getattr__(self, name: str) -> Any:
        return getattr(threading, name)


class _RecordingPool(BrokerCallPool):
    """A real pool that reports when it was closed, and can run a hook or fail first."""

    def __init__(
        self,
        events: list[str],
        *,
        before_close: Callable[[], None] | None = None,
        fail_close: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.events = events
        self.before_close = before_close
        self.fail_close = fail_close

    def close(self, timeout_ns: int = DEFAULT_CLOSE_TIMEOUT_NS) -> CloseReport:
        if self.fail_close:
            raise RuntimeError("pool close failed")
        if self.before_close is not None:
            self.before_close()
        report = super().close(timeout_ns)
        self.events.append("pool_closed")
        return report


@pytest.fixture
def events() -> list[str]:
    return []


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
        client.get_exchange = MagicMock(return_value="TSE")
        client.mode = "simulation"
        client.activate_ca = False
        yield OrderAdapter(config_path=str(cfg), order_queue=asyncio.Queue(maxsize=128), broker_client=client)


def _build_system(adapter: OrderAdapter, events: list[str]) -> HFTSystem:
    registry = SimpleNamespace(
        bus=SimpleNamespace(),
        raw_queue=asyncio.Queue(),
        raw_exec_queue=asyncio.Queue(),
        risk_queue=asyncio.Queue(),
        order_queue=asyncio.Queue(),
        recorder_queue=asyncio.Queue(),
        position_store=SimpleNamespace(),
        order_id_map={},
        storm_guard=_StormGuard(),
        md_client=SimpleNamespace(),
        order_client=_OrderClient(events),
        client=SimpleNamespace(),
        symbol_metadata=SimpleNamespace(),
        price_scale_provider=SimpleNamespace(),
        md_service=_Runner(),
        order_adapter=adapter,
        execution_gateway=_ExecutionGateway(),
        exec_service=_Runner(),
        risk_engine=_Runner(),
        recon_service=_Runner(),
        strategy_runner=_Runner(),
        recorder=_Runner(),
        gateway_service=None,
        checkpoint_writer=None,
        evidence_writer=MagicMock(),
    )
    bootstrapper = MagicMock()
    bootstrapper.build.return_value = registry
    with patch("hft_platform.services.system.SystemBootstrapper", return_value=bootstrapper):
        return HFTSystem({})


def _cancel_recorder(events: list[str]) -> Callable[[Any], dict[str, bool]]:
    def cancel_order(trade: Any) -> dict[str, bool]:
        events.append("cancel_attempted")
        return {"cancelled": True}

    return cancel_order


async def _threads_gone(pool: BrokerCallPool) -> None:
    for _ in range(3000):
        if pool.stats().threads == 0:
            return
        await asyncio.sleep(0.001)


@pytest.mark.asyncio
async def test_stop_async_attempts_the_live_cancel_then_closes_the_pool_then_logs_out(adapter, events):
    pool = _RecordingPool(events, name="bw-shutdown-order", core_workers=1)
    adapter._broker_pool = pool
    adapter.client.cancel_order = _cancel_recorder(events)
    adapter.live_orders["TMFL6:1"] = SimpleNamespace(order=SimpleNamespace(id="O1"))
    system = _build_system(adapter, events)

    await system.stop_async()

    assert events == ["cancel_attempted", "pool_closed", "logout"]
    assert pool.closed is True


@pytest.mark.asyncio
async def test_stop_async_stops_the_pool_threads_and_refuses_a_call_made_after_close(adapter, events):
    pool = _RecordingPool(events, name="bw-shutdown-threads", core_workers=1)
    adapter._broker_pool = pool
    assert await adapter._run_blocking_call(lambda: "warm") == "warm"
    assert pool.stats().threads >= 1
    system = _build_system(adapter, events)

    await system.stop_async()
    await asyncio.wait_for(_threads_gone(pool), timeout=10.0)

    assert pool.stats().threads == 0
    with pytest.raises(BrokerPoolClosed):
        await adapter._run_blocking_call(lambda: "late")
    assert pool.stats().refused_closed == 1


@pytest.mark.asyncio
async def test_stop_async_refuses_a_queued_new_call_and_attempts_a_queued_cancel_before_logout(
    adapter, events, monkeypatch
):
    monkeypatch.setattr(system_mod, "_BROKER_POOL_CLOSE_TIMEOUT_NS", 30_000_000)
    occupied = threading.Event()
    free_occupier = threading.Event()
    cancel_entered = threading.Event()
    free_cancel = threading.Event()
    place = MagicMock(name="place_order")

    def occupy() -> None:
        occupied.set()
        free_occupier.wait(10.0)

    def cancel_order(trade: Any) -> dict[str, bool]:
        events.append("cancel_attempted")
        cancel_entered.set()
        free_cancel.wait(10.0)
        return {"cancelled": True}

    def let_the_worker_reach_the_queue() -> None:
        free_occupier.set()
        assert cancel_entered.wait(5.0)

    pool = _RecordingPool(
        events,
        before_close=let_the_worker_reach_the_queue,
        name="bw-shutdown-queued",
        core_workers=1,
        max_new=4,
        max_safety=4,
    )
    adapter._broker_pool = pool
    adapter.client.cancel_order = cancel_order
    monkeypatch.setattr(broker_worker_mod, "threading", _OneRealThreadThreading())
    system = _build_system(adapter, events)
    try:
        occupier = asyncio.ensure_future(adapter._run_blocking_call(occupy))
        assert await asyncio.to_thread(occupied.wait, 5.0)
        cancel_call = asyncio.ensure_future(adapter._run_blocking_call(adapter.client.cancel_order, "trade"))
        new_call = asyncio.ensure_future(adapter._run_blocking_call(place, _safety=False))
        await asyncio.sleep(0)
        queued = pool.stats()
        assert (queued.inflight_new, queued.inflight_safety) == (2, 1)

        await system.stop_async()

        assert events == ["cancel_attempted", "pool_closed", "logout"]
        with pytest.raises(BrokerPoolClosed):
            await asyncio.wait_for(new_call, timeout=5.0)
        place.assert_not_called()
        assert pool.stats().rejected_on_close == 1
        free_cancel.set()
        assert await asyncio.wait_for(cancel_call, timeout=5.0) == {"cancelled": True}
        await asyncio.wait_for(occupier, timeout=5.0)
    finally:
        free_occupier.set()
        free_cancel.set()


@pytest.mark.asyncio
async def test_stop_async_waits_for_a_detached_cancel_dispatch_before_closing_the_pool(adapter, events, monkeypatch):
    pool = _RecordingPool(events, name="bw-shutdown-detached", core_workers=1)
    adapter._broker_pool = pool
    adapter.client.cancel_order = _cancel_recorder(events)
    drained = asyncio.Event()
    original_drain = OrderAdapter.drain_and_cancel

    async def drain_then_release_the_dispatch(self: OrderAdapter, *args: Any, **kwargs: Any) -> int:
        cancelled = await original_drain(self, *args, **kwargs)
        drained.set()
        return cancelled

    monkeypatch.setattr(OrderAdapter, "drain_and_cancel", drain_then_release_the_dispatch)

    async def detached_cancel() -> Any:
        await drained.wait()
        return await adapter._run_blocking_call(adapter.client.cancel_order, "trade")

    dispatch = asyncio.ensure_future(detached_cancel())
    adapter._background_tasks.add(dispatch)
    dispatch.add_done_callback(adapter._background_tasks.discard)
    system = _build_system(adapter, events)

    await system.stop_async()

    assert dispatch.done()
    assert dispatch.result() == {"cancelled": True}
    assert events == ["cancel_attempted", "pool_closed", "logout"]


@pytest.mark.asyncio
async def test_stop_async_still_logs_out_when_the_pool_close_fails(adapter, events):
    pool = _RecordingPool(events, name="bw-shutdown-fail", core_workers=1, fail_close=True)
    adapter._broker_pool = pool
    system = _build_system(adapter, events)

    await system.stop_async()

    assert events == ["logout"]
    assert pool.closed is False


@pytest.mark.asyncio
async def test_sync_stop_without_a_running_loop_closes_the_pool_before_logout_and_refuses_queued_new(
    adapter, events, monkeypatch
):
    monkeypatch.setattr(system_mod, "_BROKER_POOL_CLOSE_TIMEOUT_NS", 0)
    pool = _RecordingPool(events, name="bw-shutdown-sync", core_workers=1)
    adapter._broker_pool = pool
    place = MagicMock(name="place_order")
    monkeypatch.setattr(broker_worker_mod, "threading", _InertThreading())
    system = _build_system(adapter, events)
    system.loop = None
    monkeypatch.setattr(system, "_sync_drain_recorder", lambda: None)
    new_call = asyncio.ensure_future(adapter._run_blocking_call(place, _safety=False))
    await asyncio.sleep(0)
    assert pool.stats().inflight_new == 1

    system.stop()

    assert events == ["pool_closed", "logout"]
    with pytest.raises(BrokerPoolClosed):
        await asyncio.wait_for(new_call, timeout=5.0)
    place.assert_not_called()
