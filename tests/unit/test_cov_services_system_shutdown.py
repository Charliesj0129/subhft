"""HFTSystem shutdown order, execution-callback buffering and the recorder bridge, when their steps fail.

Shutdown must keep going past any failed step (a recorder that will not drain, a pool that will not close, a task
that raises on cancel) because the steps after it are what flush the durable state. The execution callback runs on a
broker thread and must neither drop a fill nor block, and the bridge must count what it cannot enqueue.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest import mock

import pytest

from hft_platform.observability.metrics import MetricsRegistry
from hft_platform.services import system as system_module
from hft_platform.services.system import HFTSystem


class _Service:
    def __init__(self) -> None:
        self.running = True

    async def run(self) -> None:
        await asyncio.sleep(0)


class _Exec(_Service):
    async def stop(self) -> int:
        return 0

    async def flush_fill_dedup(self) -> None:
        return None

    def persist_fill_dedup(self) -> None:
        return None


class _Adapter(_Service):
    async def drain_and_cancel(self) -> int:
        return 0

    async def flush_order_id_map(self) -> None:
        return None

    def persist_order_id_map(self) -> None:
        return None


class _Stoppable(_Service):
    def stop(self) -> None:
        return None


def _registry(**overrides) -> SimpleNamespace:
    values = dict(
        bus=SimpleNamespace(),
        raw_queue=asyncio.Queue(),
        raw_exec_queue=asyncio.Queue(),
        risk_queue=asyncio.Queue(),
        order_queue=asyncio.Queue(),
        recorder_queue=asyncio.Queue(),
        position_store=SimpleNamespace(),
        order_id_map={},
        storm_guard=SimpleNamespace(),
        md_client=SimpleNamespace(),
        order_client=SimpleNamespace(),
        client=SimpleNamespace(),
        symbol_metadata=SimpleNamespace(),
        price_scale_provider=SimpleNamespace(),
        md_service=_Service(),
        order_adapter=_Adapter(),
        execution_gateway=_Stoppable(),
        exec_service=_Exec(),
        risk_engine=_Service(),
        recon_service=_Service(),
        strategy_runner=_Service(),
        recorder=_Service(),
        gateway_service=None,
        platform_degrade_controller=SimpleNamespace(),
        platform_degrade_inputs=SimpleNamespace(bind_runtime_probes=lambda **kwargs: None),
    )
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def build(monkeypatch):
    monkeypatch.setenv("HFT_ORDER_MODE", "sim")

    def _build(**overrides) -> HFTSystem:
        registry = _registry(**overrides)
        bootstrapper = SimpleNamespace(
            build=lambda: registry,
            hotpath_assembly=None,
            teardown=lambda: None,
            build_platform_degrade_inputs=lambda **kwargs: registry.platform_degrade_inputs,
        )
        with mock.patch.object(system_module, "SystemBootstrapper", return_value=bootstrapper):
            system = HFTSystem({})
        system.evidence_writer = SimpleNamespace(record_transition=lambda **kwargs: None)
        system.health_server = SimpleNamespace(stop=lambda: None)
        system.session_hook_manager = SimpleNamespace(stop=lambda: None)
        return system

    return _build


def _events(logs: list[dict], name: str) -> list[dict]:
    return [entry for entry in logs if entry["event"] == name]


def _patched_asyncio(**overrides):
    return SimpleNamespace(**{**vars(asyncio), **overrides})


class TestStopAsyncOrdering:
    @pytest.mark.asyncio
    async def test_the_watchdog_and_the_recovery_coordinator_are_stopped_before_services(self, build):
        calls: list[str] = []
        system = build()
        system._loop_watchdog = SimpleNamespace(stop=lambda: calls.append("watchdog"))
        system.auto_recovery = SimpleNamespace(stop=lambda: calls.append("recovery"))

        await system.stop_async()

        assert calls == ["watchdog", "recovery"]
        assert system.md_service.running is False
        assert system.running is False

    @pytest.mark.asyncio
    async def test_unrecovered_dlq_fills_are_reported_critical_at_shutdown(self, build, module_log_sink):
        logs = module_log_sink(system_module)
        dlq = SimpleNamespace(persist=lambda: None, last_unrecovered=3)
        system = build()

        with mock.patch("hft_platform.execution.fill_dlq.get_orphaned_fill_dlq", return_value=dlq):
            await system.stop_async()

        entry = _events(logs, "fill_dlq_fills_without_durable_copy_at_shutdown")[0]
        assert (entry["log_level"], entry["count"]) == ("critical", 3)

    @pytest.mark.asyncio
    async def test_a_failed_dlq_persist_is_logged_and_shutdown_continues(self, build, module_log_sink):
        logs = module_log_sink(system_module)
        dlq = SimpleNamespace(persist=mock.Mock(side_effect=OSError("ENOSPC")), last_unrecovered=0)
        system = build()
        system.checkpoint_writer = SimpleNamespace(write_checkpoint=mock.Mock())

        with mock.patch("hft_platform.execution.fill_dlq.get_orphaned_fill_dlq", return_value=dlq):
            await system.stop_async()

        assert _events(logs, "fill_dlq_persist_failed_shutdown")[0]["error"] == "ENOSPC"
        system.checkpoint_writer.write_checkpoint.assert_called_once()

    @pytest.mark.asyncio
    async def test_a_failed_broker_pool_close_is_logged_and_shutdown_continues(self, build, module_log_sink):
        logs = module_log_sink(system_module)
        system = build()
        system.checkpoint_writer = SimpleNamespace(write_checkpoint=mock.Mock())
        system._settle_and_close_order_broker_pool = mock.AsyncMock(side_effect=RuntimeError("pool wedged"))

        await system.stop_async()

        assert _events(logs, "broker_pool_close_failed_shutdown")[0]["error"] == "pool wedged"
        system.checkpoint_writer.write_checkpoint.assert_called_once()

    @pytest.mark.asyncio
    async def test_an_incomplete_decision_trace_drain_is_reported(self, build, module_log_sink):
        logs = module_log_sink(system_module)
        system = build()

        with mock.patch("hft_platform.diagnostics.trace.stop_trace_sampler", mock.AsyncMock(return_value=False)):
            await system.stop_async()

        assert _events(logs, "decision_trace_shutdown_incomplete")[0]["log_level"] == "error"

    @pytest.mark.asyncio
    async def test_a_complete_trace_drain_is_not_reported(self, build, module_log_sink):
        logs = module_log_sink(system_module)
        system = build()

        with mock.patch("hft_platform.diagnostics.trace.stop_trace_sampler", mock.AsyncMock(return_value=True)):
            await system.stop_async()

        assert _events(logs, "decision_trace_shutdown_incomplete") == []
        assert _events(logs, "System stopped and tasks cleaned up")


class _GatedRecorder:
    def __init__(self, gate: asyncio.Event) -> None:
        self._gate = gate
        self._running = True

    @property
    def running(self) -> bool:
        return self._running

    @running.setter
    def running(self, value: bool) -> None:
        self._running = value
        if not value:
            self._gate.set()


class TestStopAsyncTaskCleanup:
    @pytest.mark.asyncio
    async def test_a_cancelled_recorder_bridge_is_awaited_quietly(self, build, module_log_sink):
        logs = module_log_sink(system_module)
        system = build()
        bridge = asyncio.create_task(asyncio.sleep(30))
        system.tasks = {"recorder_bridge": bridge}

        await system.stop_async()

        assert bridge.cancelled()
        assert _events(logs, "recorder_bridge cleanup error") == []
        assert system.tasks == {}

    @pytest.mark.asyncio
    async def test_a_recorder_bridge_that_fails_while_cancelling_is_logged(self, build, module_log_sink):
        logs = module_log_sink(system_module)
        system = build()

        async def _bridge() -> None:
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                raise RuntimeError("bridge flush failed") from None

        system.tasks = {"recorder_bridge": asyncio.create_task(_bridge())}
        await asyncio.sleep(0)

        await system.stop_async()

        assert _events(logs, "recorder_bridge cleanup error")[0]["error"] == "bridge flush failed"

    @pytest.mark.asyncio
    async def test_a_recorder_waiting_on_an_empty_queue_is_woken_and_not_timed_out(self, build, module_log_sink):
        logs = module_log_sink(system_module)
        system = build()
        recorder = system.recorder = SimpleNamespace(running=True)

        async def _recorder_run() -> None:
            while recorder.running:
                await system.recorder_queue.get()

        system.tasks = {"recorder": asyncio.create_task(_recorder_run())}
        await asyncio.sleep(0)

        async with asyncio.timeout(20):
            await system.stop_async()

        assert _events(logs, "Recorder shutdown complete")
        assert _events(logs, "Recorder shutdown timeout, cancelling") == []

    @pytest.mark.asyncio
    async def test_a_recorder_that_fails_its_shutdown_flush_is_logged(self, build, module_log_sink):
        logs = module_log_sink(system_module)
        gate = asyncio.Event()

        async def _recorder_run() -> None:
            await gate.wait()
            raise RuntimeError("flush failed")

        system = build(recorder=_GatedRecorder(gate))
        system.tasks = {"recorder": asyncio.create_task(_recorder_run())}
        await asyncio.sleep(0)

        await system.stop_async()

        assert _events(logs, "Recorder shutdown error")[0]["error"] == "flush failed"
        assert system.recorder.running is False

    @pytest.mark.asyncio
    async def test_a_recorder_cancelled_during_its_flush_does_not_abort_shutdown(self, build, module_log_sink):
        logs = module_log_sink(system_module)
        gate = asyncio.Event()

        async def _recorder_run() -> None:
            await gate.wait()
            raise asyncio.CancelledError

        system = build(recorder=_GatedRecorder(gate))
        system.tasks = {"recorder": asyncio.create_task(_recorder_run())}
        await asyncio.sleep(0)

        await system.stop_async()

        assert _events(logs, "Recorder shutdown error") == []
        assert _events(logs, "Recorder shutdown complete") == []
        assert _events(logs, "System stopped and tasks cleaned up")

    @pytest.mark.asyncio
    async def test_a_system_without_a_recorder_skips_the_drain_signal(self, build):
        system = build()
        system.recorder = None

        await system.stop_async()

        assert system.tasks == {}

    @pytest.mark.asyncio
    async def test_a_task_that_raises_while_cancelling_is_logged_and_finished_tasks_are_skipped(
        self, build, module_log_sink
    ):
        logs = module_log_sink(system_module)
        system = build()
        done = asyncio.create_task(asyncio.sleep(0))
        await done

        async def _stubborn() -> None:
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                raise RuntimeError("cleanup failed") from None

        stubborn = asyncio.create_task(_stubborn())
        await asyncio.sleep(0)
        system.tasks = {"done": done, "stubborn": stubborn}

        await system.stop_async()

        [entry] = _events(logs, "Task cleanup error")
        assert (entry["task"], entry["error"]) == ("stubborn", "cleanup failed")
        assert system.tasks == {}

    @pytest.mark.asyncio
    async def test_cleanup_tasks_reports_a_task_that_raises_and_clears_the_table(self, build, module_log_sink):
        logs = module_log_sink(system_module)
        system = build()
        torn_down: list[str] = []
        system._teardown_bootstrap = lambda: torn_down.append("bootstrap")

        async def _stubborn() -> None:
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                raise RuntimeError("cleanup failed") from None

        stubborn = asyncio.create_task(_stubborn())
        await asyncio.sleep(0)
        system.tasks = {"stubborn": stubborn}

        await system._cleanup_tasks()

        assert _events(logs, "Task cleanup error")[0]["task"] == "stubborn"
        assert system.tasks == {}
        assert torn_down == ["bootstrap"]


class TestSynchronousStop:
    def test_the_watchdog_is_stopped_before_the_sync_drain(self, build):
        order: list[str] = []
        system = build()
        system._loop_watchdog = SimpleNamespace(stop=lambda: order.append("watchdog"))
        system.loop = None
        system._sync_drain_recorder = lambda: order.append("drain")
        system._stop_hotpath_sync = lambda: order.append("hotpath")
        system._close_order_broker_pool = lambda: order.append("pool")
        system._teardown_bootstrap = lambda: order.append("teardown")

        system.stop()

        assert order == ["watchdog", "drain", "hotpath", "pool", "teardown"]
        assert system.running is False


class TestProbeLoop:
    @pytest.mark.asyncio
    async def test_the_probe_records_a_peak_without_a_histogram(self, build, monkeypatch):
        system = build()
        system.running = True
        real = MetricsRegistry.get()

        class _View:
            def __getattr__(self, name):
                if name == "event_loop_probe_lag_ms":
                    raise AttributeError(name)
                return getattr(real, name)

        monkeypatch.setattr(MetricsRegistry, "get", staticmethod(lambda: _View()))
        sleeps = 0

        async def _sleep(delay, *args, **kwargs):
            nonlocal sleeps
            sleeps += 1
            if sleeps >= 2:
                system.running = False

        monkeypatch.setattr(system_module, "asyncio", _patched_asyncio(sleep=_sleep))

        await system._probe_event_loop_lag()

        assert system._loop_probe_samples == 2
        assert system._loop_probe_peak_ms >= 0.0


class TestExecCallbackAttribution:
    def _adapter(self) -> SimpleNamespace:
        return SimpleNamespace(
            order_id_resolver=None,
            resolve_strategy_from_deal_candidates=mock.Mock(side_effect=AssertionError("no symbols to resolve")),
            peek_strategy_from_pending_candidates=mock.Mock(side_effect=AssertionError("no symbols to resolve")),
            peek_order_key_from_pending_candidates=mock.Mock(side_effect=AssertionError("no symbols to resolve")),
        )

    def test_an_order_ack_with_an_action_but_no_symbol_is_buffered_unattributed(self, build):
        system = build()
        system.order_adapter = self._adapter()
        system.running = False
        data = {"payload": {"action": "Buy"}}

        system._on_exec("order", data)

        assert "_resolved_strategy_id" not in data
        assert "_resolved_order_key" not in data
        [event] = list(system._exec_overflow_buf)
        assert event.topic == "order"

    def test_a_deal_with_an_action_but_no_symbol_is_buffered_unattributed(self, build):
        system = build()
        system.order_adapter = self._adapter()
        system.running = False
        data = {"payload": {"action": "Sell"}}

        system._on_exec("deal", data)

        assert "_resolved_strategy_id" not in data
        assert len(system._exec_overflow_buf) == 1

    def test_a_full_buffer_before_the_loop_exists_persists_the_fill_even_when_metrics_are_down(
        self, build, monkeypatch
    ):
        system = build()
        system.running = True
        system.loop = None
        system._EXEC_OVERFLOW_MAX = 1
        system._exec_overflow_buf.append("already buffered")
        persisted: list = []
        system._persist_lost_exec_event = persisted.append
        monkeypatch.setattr(MetricsRegistry, "get", mock.Mock(side_effect=RuntimeError("metrics not ready")))

        system._on_exec("deal", {"payload": {}})

        assert system._exec_overflow_evicted == 1
        assert system._exec_startup_overflow_lost is True
        assert len(persisted) == 1
        assert persisted[0].topic == "deal"
        assert list(system._exec_overflow_buf) == ["already buffered"]


def _consumer(events):
    async def _gen():
        for item in events:
            yield item

    return _gen()


def _bridge_system(build, events, *, monkeypatch, **flags) -> HFTSystem:
    system = build()
    system.bus = SimpleNamespace(
        consume=lambda **kwargs: _consumer(events),
        consume_batch=lambda size, **kwargs: _consumer([events[i : i + size] for i in range(0, len(events), size)]),
    )
    system._md_record_direct = flags.get("md", False)
    system._fill_record_direct = flags.get("fill", False)
    system._order_record_direct = flags.get("order", False)
    monkeypatch.setattr(
        "hft_platform.recorder.mapper.map_event_to_record",
        lambda event, metadata, codec: ("market_data", {"event": event.name}),
    )
    return system


class TestRecorderBridge:
    @pytest.mark.asyncio
    async def test_market_data_is_skipped_when_it_is_recorded_directly(self, build, monkeypatch):
        from hft_platform.events import BidAskEvent, TickEvent

        tick = mock.Mock(spec=TickEvent)
        tick.name = "tick"
        bidask = mock.Mock(spec=BidAskEvent)
        bidask.name = "bidask"
        other = SimpleNamespace(name="other")
        system = _bridge_system(build, [tick, bidask, other], monkeypatch=monkeypatch, md=True)

        await system._recorder_bridge()

        assert system.recorder_queue.qsize() == 1
        assert system.recorder_queue.get_nowait() == {"topic": "market_data", "data": {"event": "other"}}

    @pytest.mark.asyncio
    async def test_only_the_first_drop_of_a_full_queue_is_logged_and_every_drop_is_counted(
        self, build, monkeypatch, module_log_sink
    ):
        logs = module_log_sink(system_module)
        events = [SimpleNamespace(name=f"e{i}") for i in range(3)]
        system = _bridge_system(build, events, monkeypatch=monkeypatch)
        system.recorder_queue = asyncio.Queue(maxsize=1)
        system.recorder_queue.put_nowait({"topic": "market_data", "data": {}})
        counter = MetricsRegistry.get().recorder_bridge_drops_total.labels(topic="market_data")
        before = counter._value.get()

        await system._recorder_bridge()

        assert system._recorder_bridge_drops == 3
        assert counter._value.get() == before + 3
        [entry] = _events(logs, "recorder_bridge_queue_full")
        assert (entry["topic"], entry["drops"]) == ("market_data", 1)

    @pytest.mark.asyncio
    async def test_batched_consumption_records_every_event_in_every_batch(self, build, monkeypatch):
        monkeypatch.setenv("HFT_BUS_BATCH_SIZE", "2")
        events = [SimpleNamespace(name=f"e{i}") for i in range(3)]
        system = _bridge_system(build, events, monkeypatch=monkeypatch)

        await system._recorder_bridge()

        drained = [system.recorder_queue.get_nowait()["data"]["event"] for _ in range(system.recorder_queue.qsize())]
        assert drained == ["e0", "e1", "e2"]

    @pytest.mark.asyncio
    async def test_the_bridge_exits_at_once_when_everything_is_recorded_directly(self, build, monkeypatch):
        system = _bridge_system(
            build, [SimpleNamespace(name="x")], monkeypatch=monkeypatch, md=True, fill=True, order=True
        )

        await system._recorder_bridge()

        assert system.recorder_queue.qsize() == 0
