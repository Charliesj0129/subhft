"""HFTSystem.run: what boots, in what order, and what each startup failure leaves behind.

The engine is built through its real constructor over small stand-in services; the supervisor, the shutdown and the
recording of services are replaced so each test reads exactly what run() decides.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest import mock

import pytest

from hft_platform.contracts.strategy import StormGuardState
from hft_platform.execution.checkpoint import checkpoint_identity
from hft_platform.risk import kill_switch, manual_latches
from hft_platform.services import system as system_module
from hft_platform.services.system import HFTSystem


class _Runner:
    def __init__(self) -> None:
        self.running = True

    async def run(self) -> None:
        await asyncio.sleep(0)


class _OrderClient:
    def __init__(self, *, login_result=True, login_error: Exception | None = None) -> None:
        self.login_result = login_result
        self.login_error = login_error
        self.logins = 0
        self.callbacks = None
        self.contracts_ready = True

    def login(self):
        self.logins += 1
        if self.login_error is not None:
            raise self.login_error
        return self.login_result

    def set_execution_callbacks(self, on_order, on_deal) -> None:
        self.callbacks = (on_order, on_deal)

    def get_default_account_id(self) -> str:
        return "acc-1"


class _Guard:
    def __init__(self) -> None:
        self.state = StormGuardState.NORMAL
        self.halts: list[str] = []
        self.kill_holds: list[bool] = []
        self.latch_holds: list[bool] = []
        self.loop = None

    def bind_loop(self, loop) -> None:
        self.loop = loop

    def trigger_halt(self, reason: str) -> None:
        self.halts.append(reason)
        self.state = StormGuardState.HALT

    def set_kill_switch_hold(self, hold: bool) -> None:
        self.kill_holds.append(hold)

    def set_manual_latch_hold(self, hold: bool) -> None:
        self.latch_holds.append(hold)

    def set_position_conflict(self, source: str, active: bool) -> None:
        return None

    def attach_halt_causes(self, causes) -> None:
        return None

    def update(self, **kwargs) -> None:
        return None


class _Bus:
    cursor = 7

    def __init__(self) -> None:
        self.reserved: list[tuple[str, int]] = []

    def reserve_consumer(self, name: str, cursor: int) -> None:
        self.reserved.append((name, cursor))


class _Strategies(_Runner):
    def __init__(self, *, rejection_queue=None) -> None:
        super().__init__()
        self._rejection_queue = rejection_queue
        self.start_cursor = None

    def set_start_cursor(self, cursor: int) -> None:
        self.start_cursor = cursor

    async def _run_rejection_consumer(self) -> None:
        await asyncio.sleep(0)


class _AuditWriter:
    def __init__(self) -> None:
        self._writer = None
        self.started = False

    def set_writer(self, writer) -> None:
        self._writer = writer

    async def start(self) -> None:
        self.started = True


class _Journal:
    def __init__(self) -> None:
        self.started = False
        self.closed = False

    async def start(self) -> None:
        self.started = True

    def close(self) -> None:
        self.closed = True


class _Recovery:
    def __init__(self, *, halted=False, source="checkpoint", mismatches=None) -> None:
        self.halted = halted
        self.source = source
        self.mismatches = mismatches if mismatches is not None else []
        self.positions_loaded = 2
        self.auto_corrected = 0


class _Verifier:
    def __init__(self, *, result: _Recovery | None = None, error: Exception | None = None) -> None:
        self.result = result or _Recovery()
        self.error = error
        self.calls: list[str] = []
        self.identity = None

    async def recover(self, *, account_id: str):
        self.calls.append(account_id)
        if self.error is not None:
            raise self.error
        return self.result


class _Reconciler:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.runs = 0

    async def run(self, live_since_ns=None, live_deals=()):
        self.runs += 1
        if self.error is not None:
            raise self.error
        return SimpleNamespace(broker_fills=1, platform_fills=1, inserted=0, broker_query_error=None, errors=[])


class _Checkpoint(_Runner):
    def __init__(self) -> None:
        super().__init__()
        self.identity = None

    def write_checkpoint(self) -> None:
        return None


def _registry(**overrides) -> SimpleNamespace:
    values = dict(
        bus=_Bus(),
        raw_queue=asyncio.Queue(),
        raw_exec_queue=asyncio.Queue(),
        risk_queue=asyncio.Queue(),
        order_queue=asyncio.Queue(),
        recorder_queue=asyncio.Queue(),
        position_store=SimpleNamespace(),
        order_id_map={},
        storm_guard=_Guard(),
        md_client=SimpleNamespace(),
        order_client=_OrderClient(),
        client=SimpleNamespace(),
        symbol_metadata=SimpleNamespace(),
        price_scale_provider=SimpleNamespace(),
        md_service=_Runner(),
        order_adapter=_Runner(),
        execution_gateway=_Runner(),
        exec_service=_Runner(),
        risk_engine=_Runner(),
        recon_service=_Runner(),
        strategy_runner=_Strategies(),
        recorder=_Runner(),
        gateway_service=None,
        broker_id="Shioaji",
        account_id="acc-1",
        platform_degrade_controller=SimpleNamespace(),
        platform_degrade_inputs=SimpleNamespace(bind_runtime_probes=lambda **kwargs: None),
        deferred_tasks=[],
    )
    values.update(overrides)
    return SimpleNamespace(**values)


class _Watchdog:
    instances: list["_Watchdog"] = []

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        self.started = False
        _Watchdog.instances.append(self)

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        return None

    def beat(self) -> None:
        return None


@pytest.fixture
def harness(monkeypatch):
    monkeypatch.setenv("HFT_ORDER_MODE", "sim")
    monkeypatch.setenv("HFT_AUTO_RECOVERY_ENABLED", "0")
    monkeypatch.setenv("HFT_MD_RECORD_DIRECT", "1")
    monkeypatch.setenv("HFT_PENDING_LEDGER", "off")  # the registry is a stand-in with no risk engine
    audit = _AuditWriter()
    engine_starts: list = []
    monkeypatch.setattr("hft_platform.recorder.audit.get_audit_writer", lambda *a, **k: audit)
    monkeypatch.setattr(HFTSystem, "_audit_engine_start", staticmethod(engine_starts.append))
    monkeypatch.setattr(system_module, "LoopStallWatchdog", _Watchdog)
    _Watchdog.instances = []

    def build(*, hotpath=None, **overrides) -> HFTSystem:
        registry = _registry(**overrides)
        bootstrapper = SimpleNamespace(
            build=lambda: registry,
            hotpath_assembly=hotpath,
            teardown=lambda: None,
            build_platform_degrade_inputs=lambda **kwargs: registry.platform_degrade_inputs,
        )
        with mock.patch.object(system_module, "SystemBootstrapper", return_value=bootstrapper):
            system = HFTSystem({})
        system.evidence_writer = SimpleNamespace(record_transition=lambda **kwargs: None)
        system.audit = audit
        system.engine_starts = engine_starts
        return system

    return build


async def _drive(system: HFTSystem) -> list[str]:
    started: list[str] = []

    def _start_service(name, coro):
        started.append(name)
        coro.close()

    system._start_service = _start_service
    system.stop_async = mock.AsyncMock()
    system._supervise = mock.AsyncMock()
    await system.run()
    system.started = started
    return started


def _events(logs: list[dict], name: str) -> list[dict]:
    return [entry for entry in logs if entry["event"] == name]


FULL_ORDER_PLANE = [
    "health_server",
    "autonomy_monitor",
    "position_stuck_monitor",
    "recorder",
    "md",
    "exec_router",
    "risk",
    "order",
    "exec_gateway",
    "order_session_watchdog",
    "checkpoint_writer",
    "recon",
    "strat",
    "rejection_consumer",
    "pnl_exporter",
    "session_hooks",
    "loop_probe",
]


def _full_plane(harness, **overrides) -> HFTSystem:
    warmup = SimpleNamespace(on_exhausted=None)
    services = dict(
        checkpoint_writer=_Checkpoint(),
        startup_verifier=_Verifier(),
        startup_fill_reconciler=_Reconciler(),
        session_governor=SimpleNamespace(start=mock.AsyncMock()),
        autonomy_monitor=_Runner(),
        position_stuck_monitor=_Runner(),
        order_session_warmup=warmup,
        strategy_runner=_Strategies(rejection_queue=asyncio.Queue()),
    )
    services.update(overrides)
    system = harness(**services)
    system.warmup = warmup
    system.session_hook_manager = SimpleNamespace(enabled=True, run=lambda: _Runner().run())
    return system


class TestOrderPlaneStartup:
    @pytest.mark.asyncio
    async def test_a_sim_boot_starts_every_service_of_the_order_plane_in_order(self, harness):
        system = _full_plane(harness)

        started = await _drive(system)

        assert started == FULL_ORDER_PLANE
        assert system.session_governor.start.await_count == 1
        assert system.order_client.callbacks is not None
        assert system.strategy_runner.start_cursor == 7
        assert system.registry.bus.reserved == []
        assert system.warmup.on_exhausted == system._reconnect_order_session
        system.stop_async.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_recovery_and_reconciliation_run_before_the_order_services_start(self, harness):
        system = _full_plane(harness)

        await _drive(system)

        assert system.startup_verifier.calls == ["acc-1"]
        assert system.startup_fill_reconciler.runs == 1
        assert system.position_store._recovery_broker_alias == "Shioaji"
        assert system.checkpoint_writer.identity == checkpoint_identity(
            broker_id="Shioaji", account_id="acc-1", order_mode="sim"
        )
        assert system.startup_verifier.identity == system.checkpoint_writer.identity

    @pytest.mark.asyncio
    async def test_the_gateway_replaces_the_standalone_risk_engine_when_enabled(self, harness):
        system = _full_plane(harness, gateway_service=_Runner())

        started = await _drive(system)

        assert "gateway" in started
        assert "risk" not in started
        assert started.index("gateway") == started.index("exec_router") + 1

    @pytest.mark.asyncio
    async def test_a_hot_path_assembly_is_started_once_the_services_are_up(self, harness):
        hotpath = SimpleNamespace(started=0)
        hotpath.start = lambda: setattr(hotpath, "started", hotpath.started + 1)
        system = _full_plane(harness, hotpath=hotpath)

        await _drive(system)

        assert hotpath.started == 1

    @pytest.mark.asyncio
    async def test_the_pnl_exporter_can_be_switched_off(self, harness, monkeypatch):
        monkeypatch.setenv("HFT_PNL_EXPORTER_ENABLED", "off")
        system = _full_plane(harness)

        started = await _drive(system)

        assert "pnl_exporter" not in started
        assert "session_hooks" in started

    @pytest.mark.asyncio
    async def test_a_split_recording_boot_runs_the_recorder_bridge(self, harness, monkeypatch):
        monkeypatch.setenv("HFT_MD_RECORD_DIRECT", "0")
        system = _full_plane(harness)

        started = await _drive(system)

        assert "recorder_bridge" in started
        assert started.index("recorder_bridge") < started.index("pnl_exporter")
        assert system.registry.bus.reserved == [("recorder_bridge", -1)]

    @pytest.mark.asyncio
    async def test_the_stall_watchdog_is_built_from_the_environment_and_started(self, harness, monkeypatch):
        monkeypatch.setenv("HFT_LOOP_STALL_KILL_S", "42")
        monkeypatch.setenv("HFT_LOOP_STALL_CHECK_S", "2")
        monkeypatch.setenv("HFT_LOOP_STALL_WARN_S", "9")
        system = _full_plane(harness)

        await _drive(system)

        [watchdog] = _Watchdog.instances
        assert watchdog.kwargs == {"stall_kill_s": 42.0, "check_interval_s": 2.0, "warn_stall_s": 9.0}
        assert watchdog.started is True
        assert system._loop_watchdog is watchdog

    @pytest.mark.asyncio
    async def test_the_audit_writer_is_wired_into_the_order_adapter(self, harness):
        adapter = _Runner()
        adapter.set_audit_writer = lambda writer: setattr(adapter, "audit", writer)
        system = _full_plane(harness, order_adapter=adapter)

        await _drive(system)

        assert system.audit.started is True
        assert adapter.audit is system.audit

    @pytest.mark.asyncio
    async def test_an_audit_writer_that_cannot_start_is_dropped_and_boot_continues(self, harness, monkeypatch):
        system = _full_plane(harness)

        def _boom(*args, **kwargs):
            raise RuntimeError("audit store down")

        monkeypatch.setattr("hft_platform.recorder.audit.get_audit_writer", _boom)

        started = await _drive(system)

        assert system._audit_writer is None
        assert started == FULL_ORDER_PLANE
        system._supervise.assert_awaited_once()


class TestOrderLoginFailure:
    @pytest.mark.asyncio
    async def test_a_login_exception_leaves_orders_unavailable_but_boots_the_feed(self, harness, module_log_sink):
        logs = module_log_sink(system_module)
        client = _OrderClient(login_error=RuntimeError("session denied"))
        system = _full_plane(harness, order_client=client)

        started = await _drive(system)

        assert client.callbacks is None
        assert "md" in started
        [entry] = _events(logs, "order_client login failed — orders will be unavailable")
        assert entry["error"] == "session denied"
        assert _events(logs, "live_order_login_failed_startup_blocked") == []

    @pytest.mark.asyncio
    async def test_a_false_login_in_sim_mode_keeps_booting_without_execution_callbacks(self, harness, module_log_sink):
        logs = module_log_sink(system_module)
        client = _OrderClient(login_result=False)
        system = _full_plane(harness, order_client=client)

        started = await _drive(system)

        assert client.callbacks is None
        assert started == FULL_ORDER_PLANE
        assert _events(logs, "order_client login returned false — orders are unavailable")[0]["order_mode"] == "sim"


class TestStartupHaltPaths:
    @pytest.mark.asyncio
    async def test_fills_lost_during_the_startup_race_halt_the_engine_before_anything_runs(self, harness):
        system = _full_plane(harness)
        system._exec_startup_overflow_lost = True

        await _drive(system)

        assert system.storm_guard.halts == ["exec_overflow_startup_race"]

    @pytest.mark.asyncio
    async def test_a_kill_switch_file_present_at_boot_halts_and_holds(self, harness):
        kill_switch.activate("operator drill", actor="cli")
        system = _full_plane(harness)

        await _drive(system)

        assert system.storm_guard.halts == ["KILL_SWITCH_FILE: operator drill"]
        assert system.storm_guard.kill_holds == [True]

    @pytest.mark.asyncio
    async def test_an_unreadable_kill_switch_file_still_halts_the_boot(self, harness, module_log_sink, monkeypatch):
        logs = module_log_sink(system_module)
        kill_switch.activate("operator drill", actor="cli")
        monkeypatch.setattr(kill_switch, "read_reason", mock.Mock(side_effect=OSError("EIO")))
        system = _full_plane(harness)

        await _drive(system)

        assert system.storm_guard.halts == ["KILL_SWITCH_FILE: kill_switch_file_present"]
        assert system.storm_guard.kill_holds == [True]
        assert _events(logs, "kill_switch_unreadable_at_boot")[0]["error"] == "EIO"

    @pytest.mark.asyncio
    async def test_no_kill_switch_file_means_no_boot_halt(self, harness):
        system = _full_plane(harness)

        await _drive(system)

        assert system.storm_guard.halts == []
        assert system.storm_guard.kill_holds == []
        assert system.storm_guard.latch_holds == [False]

    @pytest.mark.asyncio
    async def test_an_unreadable_latch_directory_is_treated_as_a_latch(self, harness, monkeypatch):
        monkeypatch.setattr(manual_latches, "active", mock.Mock(side_effect=OSError("EACCES")))
        system = _full_plane(harness)

        await _drive(system)

        assert dict(system._manual_latches_active) == {"unreadable": "EACCES"}
        assert system.storm_guard.halts == ["MANUAL_LATCH: unreadable=EACCES"]
        assert system.storm_guard.latch_holds == [True]

    @pytest.mark.asyncio
    async def test_a_latch_file_present_at_boot_holds_halt(self, harness):
        manual_latches.activate(manual_latches.DAILY_LOSS, "DAILY_LOSS_LIMIT", actor="engine")
        system = _full_plane(harness)

        await _drive(system)

        assert system.storm_guard.halts == ["MANUAL_LATCH: daily_loss=DAILY_LOSS_LIMIT"]
        assert system.storm_guard.latch_holds == [True]

    @pytest.mark.asyncio
    async def test_the_guard_is_bound_to_the_running_loop_and_the_boot_row_is_written(self, harness):
        system = _full_plane(harness)

        await _drive(system)

        assert system.storm_guard.loop is asyncio.get_running_loop()
        assert system.engine_starts == [system.storm_guard]


class TestRecoveryOutcomes:
    @pytest.mark.asyncio
    async def test_a_recovery_mismatch_latches_the_kill_switch_and_suppresses_the_checkpoint_writer(
        self, harness, module_log_sink
    ):
        logs = module_log_sink(system_module)
        verifier = _Verifier(result=_Recovery(halted=True, source="dual", mismatches=[{"symbol": "TMFK6"}]))
        system = _full_plane(harness, startup_verifier=verifier)

        started = await _drive(system)

        assert system._recovery_halted is True
        assert system.storm_guard.halts == ["STARTUP_POSITION_RECOVERY: dual"]
        assert system.storm_guard.kill_holds == [True]
        assert kill_switch.is_active() is True
        assert "checkpoint_writer" not in started
        assert _events(logs, "checkpoint_writer_suppressed_after_recovery_halt")[0]["log_level"] == "critical"

    @pytest.mark.asyncio
    async def test_a_recovery_failure_halts_when_auto_recovery_is_off(self, harness):
        verifier = _Verifier(error=RuntimeError("broker snapshot timed out"))
        system = _full_plane(harness, startup_verifier=verifier)

        started = await _drive(system)

        assert system._recovery_halted is True
        assert system.storm_guard.halts == ["STARTUP_POSITION_RECOVERY: exception"]
        assert "checkpoint_writer" not in started
        assert kill_switch.read_reason() == "startup_position_recovery_failed"

    @pytest.mark.asyncio
    async def test_a_startup_fill_reconciliation_failure_is_logged_and_boot_continues(self, harness, module_log_sink):
        logs = module_log_sink(system_module)
        reconciler = _Reconciler(error=RuntimeError("broker query failed"))
        system = _full_plane(harness, startup_fill_reconciler=reconciler)

        started = await _drive(system)

        assert started == FULL_ORDER_PLANE
        assert _events(logs, "Startup fill reconciliation failed")[0]["error"] == "broker query failed"

    @pytest.mark.asyncio
    async def test_recovery_is_skipped_when_the_startup_recon_switch_is_off(self, harness, monkeypatch):
        monkeypatch.setenv("HFT_STARTUP_RECON_ENABLED", "0")
        system = _full_plane(harness)

        started = await _drive(system)

        assert system.startup_verifier.calls == []
        assert system.startup_fill_reconciler.runs == 0
        assert "recon" in started


def _engage(monkeypatch, coordinator) -> None:
    def _engaged(owner, order_mode: str) -> bool:
        owner._auto_recovery_pending = True
        owner.auto_recovery = coordinator
        return True

    monkeypatch.setattr(system_module, "_engage_auto_recovery", _engaged)


class TestAutoRecoveryDeferral:
    @pytest.mark.asyncio
    async def test_an_unresolved_recovery_is_deferred_to_the_coordinator(self, harness, module_log_sink, monkeypatch):
        logs = module_log_sink(system_module)
        verifier = _Verifier(result=_Recovery(halted=True, source="dual", mismatches=[{"symbol": "TMFK6"}]))
        system = _full_plane(harness, startup_verifier=verifier)
        _engage(monkeypatch, _Runner())

        started = await _drive(system)

        assert system._recovery_halted is False
        assert system.storm_guard.halts == []
        assert kill_switch.is_active() is False
        assert "checkpoint_writer" not in started
        assert "auto_recovery" in started
        assert _events(logs, "startup_recovery_unresolved_deferred_to_auto_recovery")[0]["source"] == "dual"
        latch = manual_latches.snapshot(manual_latches.RECONCILIATION_MISMATCH)
        assert latch["evidence"] == {"mismatches": [{"symbol": "TMFK6"}]}

    @pytest.mark.asyncio
    async def test_a_recovery_failure_is_deferred_to_the_coordinator(self, harness, module_log_sink, monkeypatch):
        logs = module_log_sink(system_module)
        verifier = _Verifier(error=RuntimeError("broker snapshot timed out"))
        system = _full_plane(harness, startup_verifier=verifier)
        _engage(monkeypatch, _Runner())

        started = await _drive(system)

        assert system._recovery_halted is False
        assert system.storm_guard.halts == []
        assert "auto_recovery" in started
        assert _events(logs, "startup_recovery_failed_deferred_to_auto_recovery")[0]["error"] == (
            "broker snapshot timed out"
        )
        assert manual_latches.active() == {"reconciliation_mismatch": "STARTUP_RECOVERY_UNPROVEN: exception"}


class TestAdmissionJournal:
    @pytest.mark.asyncio
    async def test_the_journal_starts_with_the_order_path_and_closes_after_shutdown(self, harness, monkeypatch):
        journal = _Journal()
        monkeypatch.setattr(system_module, "_admission_journal", lambda owner: journal)
        system = _full_plane(harness)

        await _drive(system)

        assert journal.started is True
        assert journal.closed is True

    @pytest.mark.asyncio
    async def test_the_journal_still_closes_when_shutdown_raises(self, harness, monkeypatch):
        journal = _Journal()
        monkeypatch.setattr(system_module, "_admission_journal", lambda owner: journal)
        system = _full_plane(harness)
        started: list[str] = []
        system._start_service = lambda name, coro: (started.append(name), coro.close())
        system._supervise = mock.AsyncMock()
        system.stop_async = mock.AsyncMock(side_effect=RuntimeError("shutdown failed"))

        with pytest.raises(RuntimeError, match="shutdown failed"):
            await system.run()

        assert journal.closed is True


class TestGcAndSignals:
    @pytest.mark.asyncio
    async def test_gc_is_disabled_for_the_session_and_restored_on_the_way_out(self, harness, monkeypatch):
        calls: list[str] = []
        fake_gc = SimpleNamespace(disable=lambda: calls.append("disable"), enable=lambda: calls.append("enable"))
        monkeypatch.setattr(system_module, "gc", fake_gc)
        monkeypatch.setenv("HFT_GC_DISABLE_TRADING", "1")
        system = _full_plane(harness)

        await _drive(system)

        assert calls == ["disable", "enable"]

    @pytest.mark.asyncio
    async def test_a_loop_without_signal_handlers_does_not_stop_the_boot(self, harness):
        system = _full_plane(harness)
        loop = asyncio.get_running_loop()

        with mock.patch.object(loop, "add_signal_handler", side_effect=NotImplementedError):
            started = await _drive(system)

        assert started == FULL_ORDER_PLANE

    @pytest.mark.asyncio
    async def test_deferred_boot_tasks_are_scheduled_and_a_bad_one_is_skipped(self, harness, module_log_sink):
        logs = module_log_sink(system_module)
        ran: list[str] = []

        async def _writer() -> None:
            ran.append("config_snapshot")

        system = _full_plane(harness, deferred_tasks=[_writer(), "not a coroutine"])

        await _drive(system)
        await asyncio.gather(*system._deferred_tasks)

        assert ran == ["config_snapshot"]
        assert len(system._deferred_tasks) == 1
        assert _events(logs, "deferred_task_schedule_failed")[0]["log_level"] == "warning"

    @pytest.mark.asyncio
    async def test_a_cancelled_boot_still_shuts_down_in_order(self, harness):
        system = _full_plane(harness)
        system._start_service = lambda name, coro: coro.close()
        system._supervise = mock.AsyncMock(side_effect=asyncio.CancelledError)
        system.stop_async = mock.AsyncMock()

        await system.run()

        system.stop_async.assert_awaited_once()
