"""HFTSystem._supervise: what one supervisor tick does when a collaborator is missing, broken or racing.

The system is built through its real constructor; the sleep is removed and the loop is stopped from inside the tick, so
every test reads exactly the ticks it asked for. The durable-state steps (latch sync, flatten, loss exit, degrade
state) are replaced unless the test is about them.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest import mock

import pytest

from hft_platform.contracts.strategy import IntentType
from hft_platform.observability.metrics import MetricsRegistry
from hft_platform.ops.session_governor import SessionPhase
from hft_platform.risk import kill_switch
from hft_platform.risk.storm_guard import StormGuardState
from hft_platform.services import system as system_module
from hft_platform.services.system import HFTSystem


class _Service:
    def __init__(self) -> None:
        self.running = True

    async def run(self) -> None:
        await asyncio.sleep(0)

    def leaves_during_halt(self, _intent) -> bool:
        return False


class _Guard:
    def __init__(self, state=StormGuardState.NORMAL) -> None:
        self.state = state
        self.state_reason = "spread blew out"
        self.updates: list[dict] = []
        self.halts: list[str] = []
        self.kill_holds: list[bool] = []
        self.session_active: list[bool] = []

    def update(self, **kwargs) -> None:
        self.updates.append(kwargs)

    def trigger_halt(self, reason: str) -> None:
        self.halts.append(reason)
        self.state = StormGuardState.HALT

    def set_kill_switch_hold(self, hold: bool) -> None:
        self.kill_holds.append(hold)

    def set_session_active(self, active: bool) -> None:
        self.session_active.append(active)


class _LobGuard(_Guard):
    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.lob_updates: list[dict] = []

    def update_with_lob(self, **kwargs) -> None:
        self.lob_updates.append(kwargs)


class _MetricsView:
    def __init__(self, real, hide=()) -> None:
        self._real = real
        self._hide = set(hide)

    def __getattr__(self, name):
        if name in self._hide:
            raise AttributeError(name)
        return getattr(self._real, name)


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
        storm_guard=_Guard(),
        md_client=SimpleNamespace(),
        order_client=SimpleNamespace(),
        client=SimpleNamespace(),
        symbol_metadata=SimpleNamespace(),
        price_scale_provider=SimpleNamespace(),
        md_service=_Service(),
        order_adapter=_Service(),
        execution_gateway=_Service(),
        exec_service=_Service(),
        risk_engine=SimpleNamespace(run=lambda: None, roll_daily_loss_boundary=lambda: None, validators=[], config={}),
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
def build(monkeypatch, tmp_path):
    monkeypatch.setenv("HFT_HEARTBEAT_PATH", str(tmp_path / "heartbeat"))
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
        system._sync_manual_latches = mock.AsyncMock()
        system._sync_operator_flatten = mock.AsyncMock()
        system._run_loss_exit = mock.Mock()
        return system

    return _build


def _patched_asyncio(**overrides):
    return SimpleNamespace(**{**vars(asyncio), **overrides})


async def _ticks(system: HFTSystem, monkeypatch, *, ticks: int = 1, stop: str = "degrade") -> dict:
    state = {"slept": 0, "bodies": 0}
    system.running = True

    async def _sleep(delay, *args, **kwargs):
        state["slept"] += 1
        if stop == "sleep" and state["slept"] >= ticks:
            system.running = False

    async def _degrade(*args, **kwargs):
        state["bodies"] += 1
        if stop == "degrade" and state["bodies"] >= ticks:
            system.running = False

    system._update_platform_degrade_state = _degrade
    monkeypatch.setattr(system_module, "asyncio", _patched_asyncio(sleep=_sleep))
    await system._supervise()
    return state


def _events(logs: list[dict], name: str) -> list[dict]:
    return [entry for entry in logs if entry["event"] == name]


def _gauge(name: str, **labels) -> float:
    return getattr(MetricsRegistry.get(), name).labels(**labels)._value.get()


class _Watchdog:
    def __init__(self) -> None:
        self.beats = 0

    def beat(self) -> None:
        self.beats += 1


class TestTickBookkeeping:
    @pytest.mark.asyncio
    async def test_every_tick_beats_the_stall_watchdog(self, build, monkeypatch):
        system = build()
        system._loop_watchdog = _Watchdog()

        state = await _ticks(system, monkeypatch, ticks=3)

        assert state["bodies"] == 3
        assert system._loop_watchdog.beats == 3

    @pytest.mark.asyncio
    async def test_a_missing_watchdog_does_not_stop_the_tick(self, build, monkeypatch):
        system = build()
        system._loop_watchdog = None

        await _ticks(system, monkeypatch)

        assert len(system.storm_guard.updates) == 1

    @pytest.mark.asyncio
    async def test_a_tick_without_the_duration_histogram_still_completes(self, build, monkeypatch):
        system = build()
        real = MetricsRegistry.get()
        monkeypatch.setattr(
            MetricsRegistry, "get", staticmethod(lambda: _MetricsView(real, hide=["supervisor_tick_duration_ms"]))
        )

        state = await _ticks(system, monkeypatch, ticks=2)

        assert state["bodies"] == 2
        assert len(system.storm_guard.updates) == 2

    @pytest.mark.asyncio
    async def test_the_guard_is_fed_the_feed_gap_and_the_loop_lag(self, build, monkeypatch):
        md = _Service()
        md.get_max_feed_gap_s = lambda: 3.5
        system = build(md_service=md)

        await _ticks(system, monkeypatch)

        [update] = system.storm_guard.updates
        assert update["feed_gap_s"] == 3.5
        assert update["latency_us"] >= 0


class TestTickStepFailures:
    @pytest.mark.asyncio
    async def test_a_failed_daily_loss_boundary_roll_does_not_skip_the_guard_update(
        self, build, monkeypatch, module_log_sink
    ):
        logs = module_log_sink(system_module)
        risk = SimpleNamespace(
            run=lambda: None,
            roll_daily_loss_boundary=mock.Mock(side_effect=RuntimeError("clock")),
            validators=[],
            config={},
        )
        system = build(risk_engine=risk)

        await _ticks(system, monkeypatch)

        assert _events(logs, "daily loss boundary roll failed")[0]["error"] == "clock"
        assert len(system.storm_guard.updates) == 1

    @pytest.mark.asyncio
    async def test_a_failed_loss_exit_is_logged_and_the_tick_goes_on(self, build, monkeypatch, module_log_sink):
        logs = module_log_sink(system_module)
        system = build()
        system._run_loss_exit = mock.Mock(side_effect=RuntimeError("no book"))

        await _ticks(system, monkeypatch)

        assert _events(logs, "loss exit failed")[0]["error"] == "no book"
        assert len(system.storm_guard.updates) == 1

    @pytest.mark.asyncio
    async def test_a_failed_operator_flatten_sync_is_logged_and_the_tick_goes_on(
        self, build, monkeypatch, module_log_sink
    ):
        logs = module_log_sink(system_module)
        system = build()
        system._sync_operator_flatten = mock.AsyncMock(side_effect=RuntimeError("gate unreadable"))

        await _ticks(system, monkeypatch)

        assert _events(logs, "operator flatten sync failed")[0]["error"] == "gate unreadable"
        system._run_loss_exit.assert_called_once()

    @pytest.mark.asyncio
    async def test_a_failed_latch_sync_is_logged_and_the_tick_goes_on(self, build, monkeypatch, module_log_sink):
        logs = module_log_sink(system_module)
        system = build()
        system._sync_manual_latches = mock.AsyncMock(side_effect=RuntimeError("disk"))

        await _ticks(system, monkeypatch)

        assert _events(logs, "manual latch sync failed")[0]["error"] == "disk"
        assert len(system.storm_guard.updates) == 1

    @pytest.mark.asyncio
    async def test_a_failing_guard_update_is_logged_and_does_not_stop_supervision(
        self, build, monkeypatch, module_log_sink
    ):
        logs = module_log_sink(system_module)
        guard = _Guard()
        guard.update = mock.Mock(side_effect=RuntimeError("bad input"))
        system = build(storm_guard=guard)

        state = await _ticks(system, monkeypatch, ticks=2)

        assert state["bodies"] == 2
        assert len(_events(logs, "StormGuard update call failed")) == 2


class TestSessionStateToGuard:
    @pytest.mark.asyncio
    async def test_an_open_track_marks_the_guard_session_active(self, build, monkeypatch):
        gate = SimpleNamespace(track_phases={"futures": SessionPhase.OPEN, "night": SessionPhase.CLOSED})
        system = build(session_governor=SimpleNamespace(track_gate=gate))

        await _ticks(system, monkeypatch)

        assert system.storm_guard.session_active == [True]

    @pytest.mark.asyncio
    async def test_all_tracks_closed_marks_the_guard_session_inactive(self, build, monkeypatch):
        gate = SimpleNamespace(track_phases={"futures": SessionPhase.CLOSED, "night": SessionPhase.INIT})
        system = build(session_governor=SimpleNamespace(track_gate=gate))

        await _ticks(system, monkeypatch)

        assert system.storm_guard.session_active == [False]

    @pytest.mark.asyncio
    async def test_a_governor_without_a_track_gate_leaves_the_guard_alone(self, build, monkeypatch):
        system = build(session_governor=SimpleNamespace(track_gate=None))

        await _ticks(system, monkeypatch)

        assert system.storm_guard.session_active == []

    @pytest.mark.asyncio
    async def test_an_unreadable_track_gate_is_logged_and_the_guard_still_updates(
        self, build, monkeypatch, module_log_sink
    ):
        logs = module_log_sink(system_module)

        class _BrokenGate:
            @property
            def track_phases(self):
                raise RuntimeError("phase table torn")

        system = build(session_governor=SimpleNamespace(track_gate=_BrokenGate()))

        await _ticks(system, monkeypatch)

        assert _events(logs, "StormGuard session state update failed")[0]["error"] == "phase table torn"
        assert len(system.storm_guard.updates) == 1


class TestDriftBurstFeed:
    def _books(self) -> dict:
        return {"TMFK6": SimpleNamespace(mid_price_x2=93_000_000, spread=20_000, imbalance=0.25)}

    @pytest.mark.asyncio
    async def test_a_live_book_feeds_the_detector_with_the_latched_symbol(self, build, monkeypatch):
        md = _Service()
        md.lob = SimpleNamespace(books=self._books())
        system = build(storm_guard=_LobGuard(), md_service=md)

        await _ticks(system, monkeypatch)

        [update] = system.storm_guard.lob_updates
        assert (update["mid_price_x2"], update["spread_scaled"], update["symbol"]) == (93_000_000, 20_000, "TMFK6")

    @pytest.mark.asyncio
    async def test_no_book_engine_feeds_the_detector_nothing(self, build, monkeypatch):
        md = _Service()
        md.lob = None
        system = build(storm_guard=_LobGuard(), md_service=md)

        await _ticks(system, monkeypatch)

        assert system.storm_guard.lob_updates == []

    @pytest.mark.asyncio
    async def test_a_guard_without_a_lob_input_is_not_asked_for_one(self, build, monkeypatch):
        md = _Service()
        md.lob = SimpleNamespace(books=self._books())
        system = build(md_service=md)

        await _ticks(system, monkeypatch)

        assert len(system.storm_guard.updates) == 1
        assert system._drift_burst_symbol == ""

    @pytest.mark.asyncio
    async def test_a_failing_book_read_is_logged_and_does_not_stop_the_tick(self, build, monkeypatch, module_log_sink):
        logs = module_log_sink(system_module)

        class _Broken:
            @property
            def books(self):
                raise RuntimeError("book table torn")

        md = _Service()
        md.lob = _Broken()
        system = build(storm_guard=_LobGuard(), md_service=md)

        await _ticks(system, monkeypatch)

        assert _events(logs, "StormGuard LOB drift-burst update failed")[0]["error"] == "book table torn"


class TestPerSymbolAndPoolMetrics:
    @pytest.mark.asyncio
    async def test_feed_gaps_are_exported_per_symbol(self, build, monkeypatch):
        md = _Service()
        md.get_feed_gaps_by_symbol = lambda: {"TMFK6": 2.5}
        system = build(md_service=md)

        await _ticks(system, monkeypatch)

        assert _gauge("feed_gap_by_symbol_seconds", symbol="TMFK6") == 2.5

    @pytest.mark.asyncio
    async def test_a_registry_without_the_gap_gauge_skips_the_export(self, build, monkeypatch):
        md = _Service()
        md.get_feed_gaps_by_symbol = mock.Mock(side_effect=AssertionError("must not be read"))
        system = build(md_service=md)
        real = MetricsRegistry.get()
        monkeypatch.setattr(
            MetricsRegistry, "get", staticmethod(lambda: _MetricsView(real, hide=["feed_gap_by_symbol_seconds"]))
        )

        await _ticks(system, monkeypatch)

        md.get_feed_gaps_by_symbol.assert_not_called()
        assert len(system.storm_guard.updates) == 1

    @pytest.mark.asyncio
    async def test_a_failing_gap_read_is_logged_and_does_not_stop_the_tick(self, build, monkeypatch, module_log_sink):
        logs = module_log_sink(system_module)
        md = _Service()
        md.get_feed_gaps_by_symbol = mock.Mock(side_effect=RuntimeError("no gaps"))
        system = build(md_service=md)

        await _ticks(system, monkeypatch)

        assert _events(logs, "StormGuard per-symbol metrics failed")[0]["error"] == "no gaps"
        assert len(system.storm_guard.updates) == 1

    @pytest.mark.asyncio
    async def test_the_pool_metrics_are_refreshed_every_tick(self, build, monkeypatch):
        calls: list[int] = []
        client = SimpleNamespace(update_metrics=lambda: calls.append(1))
        system = build(md_client=client)

        await _ticks(system, monkeypatch, ticks=2)

        assert calls == [1, 1]

    @pytest.mark.asyncio
    async def test_a_broken_pool_is_logged_each_tick_and_never_fatal(self, build, monkeypatch, module_log_sink):
        logs = module_log_sink(system_module)
        client = SimpleNamespace(update_metrics=mock.Mock(side_effect=RuntimeError("pool object broken")))
        system = build(md_client=client)

        state = await _ticks(system, monkeypatch, ticks=2)

        assert state["bodies"] == 2
        assert len(_events(logs, "pool_metrics_update_failed")) == 2

    @pytest.mark.asyncio
    async def test_a_client_without_pool_metrics_is_skipped(self, build, monkeypatch, module_log_sink):
        logs = module_log_sink(system_module)
        system = build(md_client=SimpleNamespace())

        await _ticks(system, monkeypatch)

        assert _events(logs, "pool_metrics_update_failed") == []


class TestKillSwitchFile:
    @pytest.mark.asyncio
    async def test_a_latch_file_under_an_existing_halt_only_refreshes_the_hold_and_actor(self, build, monkeypatch):
        kill_switch.activate("operator drill", actor="telegram")
        system = build(storm_guard=_Guard(state=StormGuardState.HALT))

        await _ticks(system, monkeypatch)

        assert system.storm_guard.halts == []
        assert system.storm_guard.kill_holds == [True]
        assert system._kill_switch_actor == "telegram"

    @pytest.mark.asyncio
    async def test_a_latch_file_halts_a_running_engine_with_the_recorded_reason(self, build, monkeypatch):
        kill_switch.activate("operator drill", actor="cli")
        system = build()

        await _ticks(system, monkeypatch)

        assert system.storm_guard.halts == ["KILL_SWITCH_FILE: operator drill"]
        assert system.storm_guard.kill_holds == [True]

    @pytest.mark.asyncio
    async def test_removing_the_latch_releases_the_hold_unless_recovery_pinned_it(self, build, monkeypatch):
        released = build()
        pinned = build()
        pinned._recovery_halted = True

        await _ticks(released, monkeypatch)
        await _ticks(pinned, monkeypatch)

        assert released.storm_guard.kill_holds == [False]
        assert pinned.storm_guard.kill_holds == [True]
        assert released._kill_switch_actor == pinned._kill_switch_actor == ""


async def _failed_task() -> asyncio.Task:
    async def _boom() -> None:
        raise RuntimeError("service died")

    task = asyncio.create_task(_boom())
    await asyncio.gather(task, return_exceptions=True)
    return task


class TestServiceHealth:
    @pytest.mark.asyncio
    async def test_a_running_task_is_left_alone(self, build, monkeypatch):
        system = build()
        live = asyncio.create_task(asyncio.sleep(30))
        system.tasks = {"md": live}
        system._try_restart_service = mock.Mock()

        try:
            await _ticks(system, monkeypatch)
        finally:
            live.cancel()

        system._try_restart_service.assert_not_called()
        assert system.storm_guard.halts == []

    @pytest.mark.asyncio
    async def test_a_service_without_a_task_is_skipped(self, build, monkeypatch):
        system = build()
        system.tasks = {}
        system._try_restart_service = mock.Mock()

        await _ticks(system, monkeypatch)

        system._try_restart_service.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_crashed_service_halts_the_guard_and_is_restarted(self, build, monkeypatch, module_log_sink):
        logs = module_log_sink(system_module)
        system = build()
        system.tasks = {"md": await _failed_task()}
        system._try_restart_service = mock.Mock()

        await _ticks(system, monkeypatch)

        assert system.storm_guard.halts == ["Critical Component Crash: MarketDataService"]
        system._try_restart_service.assert_called_once()
        assert system._try_restart_service.call_args.args[:2] == ("md", "MarketDataService")
        assert _events(logs, "Critical service task stopped")[0]["error"] == "service died"

    @pytest.mark.asyncio
    async def test_a_crash_during_shutdown_halts_but_is_not_restarted(self, build, monkeypatch):
        system = build()
        system.tasks = {"md": await _failed_task()}
        system._try_restart_service = mock.Mock()

        await _ticks(system, monkeypatch, stop="sleep")

        assert system.storm_guard.halts == ["Critical Component Crash: MarketDataService"]
        system._try_restart_service.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_clean_exit_during_shutdown_is_not_a_crash(self, build, monkeypatch):
        system = build()
        done = asyncio.create_task(asyncio.sleep(0))
        await done
        system.tasks = {"md": done}
        system._try_restart_service = mock.Mock()

        await _ticks(system, monkeypatch, stop="sleep")

        assert system.storm_guard.halts == []
        system._try_restart_service.assert_not_called()

    @pytest.mark.asyncio
    async def test_halt_stopped_order_services_stay_down_while_the_halt_holds(self, build, monkeypatch):
        system = build(storm_guard=_Guard(state=StormGuardState.HALT))
        done = asyncio.create_task(asyncio.sleep(0))
        await done
        system.tasks = {"order": done}
        system._try_restart_service = mock.Mock()

        await _ticks(system, monkeypatch)

        system._try_restart_service.assert_not_called()
        assert system.storm_guard.halts == []


class TestQueueGaugesAndLog:
    @pytest.mark.asyncio
    async def test_queue_depths_are_exported_and_logged(self, build, monkeypatch, module_log_sink):
        logs = module_log_sink(system_module)
        adapter = _Service()
        adapter._api_queue = asyncio.Queue()
        adapter._api_queue.put_nowait("x")
        adapter._api_queue.put_nowait("y")
        channel = SimpleNamespace(qsize=lambda: 7)
        system = build(order_adapter=adapter, intent_channel=channel)
        system.raw_queue.put_nowait("e")

        await _ticks(system, monkeypatch)

        assert _gauge("queue_depth", queue="gateway_api") == 2
        assert _gauge("queue_depth", queue="gateway_intent") == 7
        assert _gauge("queue_depth", queue="raw") == 1
        [entry] = _events(logs, "Queues")
        assert (entry["raw"], entry["gateway_intent"], entry["gateway_api"]) == (1, 7, 2)

    @pytest.mark.asyncio
    async def test_an_engine_without_gateway_queues_logs_only_the_core_depths(
        self, build, monkeypatch, module_log_sink
    ):
        logs = module_log_sink(system_module)
        system = build()

        await _ticks(system, monkeypatch)

        [entry] = _events(logs, "Queues")
        assert "gateway_intent" not in entry
        assert "gateway_api" not in entry
        assert entry["raw_exec"] == 0

    @pytest.mark.asyncio
    async def test_a_falsy_registry_exports_no_queue_gauges(self, build, monkeypatch):
        system = build()
        falsy = mock.MagicMock()
        falsy.__bool__.return_value = False
        monkeypatch.setattr(MetricsRegistry, "get", staticmethod(lambda: falsy))

        await _ticks(system, monkeypatch)

        falsy.queue_depth.labels.assert_not_called()
        assert len(system.storm_guard.updates) == 1

    @pytest.mark.asyncio
    async def test_facade_health_is_checked_when_the_client_supports_it(self, build, monkeypatch):
        checks: list[int] = []
        md = _Service()
        md.client = SimpleNamespace(check_facade_health=lambda: checks.append(1))
        system = build(md_service=md)

        await _ticks(system, monkeypatch)

        assert checks == [1]

    @pytest.mark.asyncio
    async def test_a_client_without_facade_health_is_not_probed(self, build, monkeypatch):
        md = _Service()
        md.client = SimpleNamespace()
        system = build(md_service=md)

        await _ticks(system, monkeypatch)

        assert len(system.storm_guard.updates) == 1


class TestPeriodicSweeps:
    @pytest.mark.asyncio
    async def test_a_failing_feature_eviction_does_not_stop_the_tick(self, build, monkeypatch):
        md = _Service()
        md.feature_engine = SimpleNamespace(evict_stale_symbols=mock.Mock(side_effect=RuntimeError("evict")))
        system = build(md_service=md)

        state = await _ticks(system, monkeypatch, ticks=2)

        assert state["bodies"] == 2
        assert md.feature_engine.evict_stale_symbols.call_count == 2

    @pytest.mark.asyncio
    async def test_the_order_adapter_is_swept_for_stale_orders_and_phantom_pendings(self, build, monkeypatch):
        adapter = _Service()
        adapter.sweep_stale_live_orders = mock.AsyncMock(side_effect=RuntimeError("sweep"))
        adapter.release_stale_phantom_pendings = mock.AsyncMock()
        system = build(order_adapter=adapter)

        await _ticks(system, monkeypatch)

        adapter.sweep_stale_live_orders.assert_awaited_once()
        adapter.release_stale_phantom_pendings.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_quote_only_engine_without_an_order_adapter_ticks_cleanly(self, build, monkeypatch):
        system = build()
        system.order_mode = "disabled"
        system.order_adapter = None

        state = await _ticks(system, monkeypatch)

        assert state["bodies"] == 1
        assert len(system.storm_guard.updates) == 1

    @pytest.mark.asyncio
    async def test_the_heartbeat_file_is_written_on_its_interval(self, build, monkeypatch, tmp_path):
        monkeypatch.setenv("HFT_HEARTBEAT_INTERVAL_S", "2")
        writes: list[str] = []
        monkeypatch.setattr(system_module, "write_heartbeat", writes.append)
        system = build()

        await _ticks(system, monkeypatch, ticks=3)

        assert writes == [str(tmp_path / "heartbeat")]


def _risk_item(intent_type: IntentType, strategy_id: str = "R47") -> SimpleNamespace:
    return SimpleNamespace(intent_type=intent_type, strategy_id=strategy_id, symbol="TMFK6")


class _ScriptedQueue:
    def __init__(self, items=(), *, empty_forever=False, full=False) -> None:
        self.items = list(items)
        self.empty_forever = empty_forever
        self.full = full

    def empty(self) -> bool:
        return False if self.empty_forever else not self.items

    def get_nowait(self):
        if self.empty_forever or not self.items:
            raise asyncio.QueueEmpty
        return self.items.pop(0)

    def task_done(self) -> None:
        return None

    def put_nowait(self, item) -> None:
        if self.full:
            raise asyncio.QueueFull
        self.items.append(item)

    def qsize(self) -> int:
        return len(self.items)


class TestHaltDrain:
    @pytest.mark.asyncio
    async def test_a_standing_halt_is_re_announced_as_a_heartbeat_once_a_minute(
        self, build, monkeypatch, module_log_sink
    ):
        logs = module_log_sink(system_module)
        system = build(storm_guard=_Guard(state=StormGuardState.HALT))
        system._halt_episode_start_mono = system._halt_log_mono = time.monotonic() - 61.0

        await _ticks(system, monkeypatch)

        [entry] = _events(logs, "System still HALTED by StormGuard - blocking orders")
        assert entry["reason"] == "spread blew out"
        assert entry["halted_for_s"] > 0
        assert _events(logs, "System HALTED by StormGuard - blocking orders") == []

    @pytest.mark.asyncio
    async def test_a_new_halt_is_announced_once_at_error_level(self, build, monkeypatch, module_log_sink):
        logs = module_log_sink(system_module)
        system = build(storm_guard=_Guard(state=StormGuardState.HALT))

        await _ticks(system, monkeypatch, ticks=2)

        [entry] = _events(logs, "System HALTED by StormGuard - blocking orders")
        assert entry["log_level"] == "error"

    @pytest.mark.asyncio
    async def test_a_risk_queue_that_empties_underneath_the_drain_ends_the_drain(self, build, monkeypatch):
        system = build(storm_guard=_Guard(state=StormGuardState.HALT))
        system.risk_queue = _ScriptedQueue(empty_forever=True)

        state = await _ticks(system, monkeypatch)

        assert state["bodies"] == 1

    @pytest.mark.asyncio
    async def test_a_full_risk_queue_loses_a_safety_intent_loudly_and_counts_it(
        self, build, monkeypatch, module_log_sink
    ):
        logs = module_log_sink(system_module)
        system = build(storm_guard=_Guard(state=StormGuardState.HALT))
        system.risk_queue = _ScriptedQueue([_risk_item(IntentType.CANCEL)], full=True)
        counter = MetricsRegistry.get().halt_drain_safety_intent_lost_total
        before = counter._value.get()

        await _ticks(system, monkeypatch)

        [entry] = _events(logs, "risk_queue_full_safety_intent_lost")
        assert (entry["log_level"], entry["strategy_id"]) == ("critical", "R47")
        assert counter._value.get() == before + 1

    @pytest.mark.asyncio
    async def test_a_failing_loss_counter_is_logged_and_the_drain_finishes(self, build, monkeypatch, module_log_sink):
        logs = module_log_sink(system_module)
        system = build(storm_guard=_Guard(state=StormGuardState.HALT))
        system.risk_queue = _ScriptedQueue([_risk_item(IntentType.FORCE_FLAT)], full=True)
        real = MetricsRegistry.get()
        broken = mock.Mock()
        broken.inc.side_effect = RuntimeError("counter gone")

        class _Proxy:
            def __getattr__(self, name):
                if name == "halt_drain_safety_intent_lost_total":
                    return broken
                return getattr(real, name)

        monkeypatch.setattr(MetricsRegistry, "get", staticmethod(lambda: _Proxy()))

        await _ticks(system, monkeypatch)

        assert _events(logs, "halt_drain_metric_inc_failed")[0]["error"] == "counter gone"

    @pytest.mark.asyncio
    async def test_a_full_intent_channel_loses_a_safety_envelope_loudly(self, build, monkeypatch, module_log_sink):
        logs = module_log_sink(system_module)
        envelope = SimpleNamespace(intent=SimpleNamespace(intent_type=IntentType.CANCEL))
        channel = SimpleNamespace(
            qsize=lambda: 0,
            drain_nowait=lambda: [envelope],
            envelope_intent_type=lambda e: IntentType.CANCEL,
            envelope_strategy_id=lambda e: "R47",
            _queue=_ScriptedQueue(full=True),
        )
        system = build(storm_guard=_Guard(state=StormGuardState.HALT), intent_channel=channel)

        await _ticks(system, monkeypatch)

        [entry] = _events(logs, "intent_channel_full_safety_intent_lost")
        assert (entry["log_level"], entry["strategy_id"]) == ("critical", "R47")

    @pytest.mark.asyncio
    async def test_a_closing_envelope_survives_and_the_rest_is_drained(self, build, monkeypatch):
        keep = SimpleNamespace(intent=SimpleNamespace(intent_type=IntentType.FORCE_FLAT))
        drop = SimpleNamespace(intent=SimpleNamespace(intent_type=IntentType.NEW))
        drained: list = []
        queue = _ScriptedQueue()
        kinds = {id(keep): ("R47", IntentType.FORCE_FLAT), id(drop): ("R47", IntentType.NEW)}
        channel = SimpleNamespace(
            qsize=lambda: 0,
            drain_nowait=lambda: [keep, drop],
            envelope_intent_type=lambda e: kinds[id(e)][1],
            envelope_strategy_id=lambda e: kinds[id(e)][0],
            _queue=queue,
        )
        system = build(storm_guard=_Guard(state=StormGuardState.HALT), intent_channel=channel)
        system._release_halt_drained = drained.append

        await _ticks(system, monkeypatch)

        assert queue.items == [keep]
        assert drained == [drop]

    @pytest.mark.asyncio
    async def test_an_order_queue_that_empties_underneath_the_drain_ends_the_drain(self, build, monkeypatch):
        system = build(storm_guard=_Guard(state=StormGuardState.HALT))
        system.order_queue = _ScriptedQueue(empty_forever=True)

        state = await _ticks(system, monkeypatch)

        assert state["bodies"] == 1

    @pytest.mark.asyncio
    async def test_a_safety_command_is_dispatched_even_when_the_adapter_keeps_no_task_set(self, build, monkeypatch):
        executed: list = []

        class _Adapter(_Service):
            async def execute(self, cmd) -> None:
                executed.append(cmd)

            async def drain_and_cancel(self, **_options) -> int:
                return 0

        cmd = SimpleNamespace(cmd_id=9, intent=_risk_item(IntentType.CANCEL))
        system = build(storm_guard=_Guard(state=StormGuardState.HALT), order_adapter=_Adapter())
        system.order_queue = _ScriptedQueue([cmd])

        await _ticks(system, monkeypatch)
        await asyncio.sleep(0)

        assert executed == [cmd]

    @pytest.mark.asyncio
    async def test_a_safety_command_whose_dispatch_cannot_start_is_logged_critical(
        self, build, monkeypatch, module_log_sink
    ):
        logs = module_log_sink(system_module)

        class _Adapter(_Service):
            def execute(self, cmd):
                raise RuntimeError("adapter closed")

            async def drain_and_cancel(self, **_options) -> int:
                return 0

        cmd = SimpleNamespace(cmd_id=9, intent=_risk_item(IntentType.FORCE_FLAT))
        system = build(storm_guard=_Guard(state=StormGuardState.HALT), order_adapter=_Adapter())
        system.order_queue = _ScriptedQueue([cmd])

        await _ticks(system, monkeypatch)

        [entry] = _events(logs, "halt_drain_safety_cmd_dispatch_failed")
        assert (entry["log_level"], entry["cmd_id"], entry["error"]) == ("critical", 9, "adapter closed")

    @pytest.mark.asyncio
    async def test_the_adapter_is_stopped_for_the_halt_and_restarted_when_it_clears(self, build, monkeypatch):
        class _Adapter(_Service):
            async def drain_and_cancel(self, **_options) -> int:
                return 0

        halted = build(storm_guard=_Guard(state=StormGuardState.HALT), order_adapter=_Adapter())
        normal = build(order_adapter=_Adapter())
        normal.order_adapter.running = False

        await _ticks(halted, monkeypatch)
        await _ticks(normal, monkeypatch)

        assert halted.order_adapter.running is False
        assert normal.order_adapter.running is True
