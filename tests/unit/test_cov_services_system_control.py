"""HFTSystem control plane: re-arm and quarantine requests, supervision lists, restart budgets and shutdown helpers.

Each test pins what the engine does when a collaborator is missing, a delete fails or a stop cannot complete, so a
failure in housekeeping can neither stop supervision nor release a stop.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from hft_platform.execution.checkpoint import checkpoint_identity
from hft_platform.observability.metrics import MetricsRegistry
from hft_platform.ops import quarantine_requests, rearm_requests
from hft_platform.services import system as system_module
from hft_platform.services.system import HFTSystem


def _bare(**attrs) -> HFTSystem:
    system = object.__new__(HFTSystem)
    for key, value in attrs.items():
        setattr(system, key, value)
    return system


def _events(logs: list[dict], name: str) -> list[dict]:
    return [entry for entry in logs if entry["event"] == name]


def _patched_asyncio(**overrides):
    return SimpleNamespace(**{**vars(asyncio), **overrides})


class _Governor:
    def __init__(self, *, tokens=None, owned=None, rearm_result=True) -> None:
        self.tokens = dict(tokens or {})
        self.owned = set(owned if owned is not None else self.tokens.values())
        self.rearm_result = rearm_result
        self.rearms: list[tuple[str, str, str]] = []
        self.quarantines: list[tuple[str, str]] = []
        self.reconciled: list[dict] = []

    def owns_token(self, token: str) -> bool:
        return token in self.owned

    def quarantine_token(self, strategy_id: str):
        return self.tokens.get(strategy_id)

    async def rearm_async(self, strategy_id: str, *, expected_token: str, request_id: str) -> bool:
        self.rearms.append((strategy_id, expected_token, request_id))
        return self.rearm_result

    async def quarantine_async(self, strategy_id: str, *, reason: str) -> None:
        self.quarantines.append((strategy_id, reason))

    def reconcile_persisted_quarantines(self, state: dict) -> None:
        self.reconciled.append(state)


def _control_plane(tmp_path: Path, governor: _Governor | None) -> HFTSystem:
    return _bare(
        manual_rearm_gate=SimpleNamespace(state_path=tmp_path / "runtime_state.json"),
        strategy_runner=SimpleNamespace(strategy_governor=governor),
        _foreign_rearm_request_ids=set(),
    )


def _rearm(tmp_path: Path, request_id: str, strategy_id: str = "R47", token: str = "tok-1"):
    return rearm_requests.RearmRequest(tmp_path / f"{request_id}.json", request_id, strategy_id, token)


def _quarantine(tmp_path: Path, request_id: str, *, age_s: float, strategy_id: str = "R47"):
    requested = time.time_ns() - int(age_s * 1e9)
    return quarantine_requests.QuarantineRequest(
        tmp_path / f"{request_id}.json", request_id, strategy_id, "operator_request", requested
    )


class TestRearmStateRead:
    def test_an_unreadable_safety_document_reads_as_none_and_warns(self, module_log_sink):
        logs = module_log_sink(system_module)
        gate = SimpleNamespace(snapshot=mock.Mock(side_effect=ValueError("torn")))
        system = _bare(manual_rearm_gate=gate)

        assert system._read_rearm_state() is None
        assert _events(logs, "manual_rearm_state_read_failed")[0]["error"] == "torn"

    def test_a_system_without_a_gate_reads_none_silently(self, module_log_sink):
        logs = module_log_sink(system_module)

        assert _bare(manual_rearm_gate=None)._read_rearm_state() is None
        assert logs == []


class TestRetireRequests:
    def test_a_failed_rearm_delete_reports_false(self, tmp_path, monkeypatch, module_log_sink):
        logs = module_log_sink(system_module)
        monkeypatch.setattr(rearm_requests, "consume", mock.Mock(side_effect=OSError("EROFS")))

        assert _bare()._retire_rearm_request(_rearm(tmp_path, "r1")) is False
        entry = _events(logs, "strategy_rearm_request_delete_failed")[0]
        assert (entry["strategy_id"], entry["request_id"], entry["error"]) == ("R47", "r1", "EROFS")

    def test_a_failed_quarantine_delete_reports_false(self, tmp_path, monkeypatch, module_log_sink):
        logs = module_log_sink(system_module)
        monkeypatch.setattr(quarantine_requests, "consume", mock.Mock(side_effect=OSError("EROFS")))

        assert _bare()._retire_quarantine_request(_quarantine(tmp_path, "q1", age_s=1)) is False
        entry = _events(logs, "strategy_quarantine_request_delete_failed")[0]
        assert (entry["strategy_id"], entry["request_id"], entry["error"]) == ("R47", "q1", "EROFS")

    def test_a_successful_quarantine_delete_removes_the_file(self, tmp_path):
        request = _quarantine(tmp_path, "q1", age_s=1)
        request.path.write_text("{}")

        assert _bare()._retire_quarantine_request(request) is True
        assert not request.path.exists()


class TestQuarantineRequestConsumption:
    @pytest.mark.asyncio
    async def test_an_expired_request_whose_delete_fails_is_left_for_the_next_tick(
        self, tmp_path, monkeypatch, module_log_sink
    ):
        logs = module_log_sink(system_module)
        governor = _Governor()
        system = _control_plane(tmp_path, governor)
        request = _quarantine(tmp_path, "q-old", age_s=90_000)
        monkeypatch.setattr(quarantine_requests, "pending", lambda base: [request])
        monkeypatch.setattr(quarantine_requests, "consume", mock.Mock(side_effect=OSError("EROFS")))

        await system._consume_strategy_quarantine_requests()

        assert governor.quarantines == []
        assert _events(logs, "strategy_quarantine_request_expired") == []
        assert len(_events(logs, "strategy_quarantine_request_delete_failed")) == 1

    @pytest.mark.asyncio
    async def test_a_duplicate_request_whose_delete_fails_does_not_report_it_retired(
        self, tmp_path, monkeypatch, module_log_sink
    ):
        logs = module_log_sink(system_module)
        governor = _Governor(tokens={"R47": "tok-1"})
        system = _control_plane(tmp_path, governor)
        request = _quarantine(tmp_path, "q-dup", age_s=5)
        monkeypatch.setattr(quarantine_requests, "pending", lambda base: [request])
        monkeypatch.setattr(quarantine_requests, "consume", mock.Mock(side_effect=OSError("EROFS")))

        await system._consume_strategy_quarantine_requests()

        assert governor.quarantines == []
        assert _events(logs, "strategy_quarantine_request_already_quarantined") == []

    @pytest.mark.asyncio
    async def test_a_duplicate_request_is_retired_without_a_second_latch(self, tmp_path, monkeypatch, module_log_sink):
        logs = module_log_sink(system_module)
        governor = _Governor(tokens={"R47": "tok-1"})
        system = _control_plane(tmp_path, governor)
        request = _quarantine(tmp_path, "q-dup", age_s=5)
        request.path.write_text("{}")
        monkeypatch.setattr(quarantine_requests, "pending", lambda base: [request])

        await system._consume_strategy_quarantine_requests()

        assert governor.quarantines == []
        assert not request.path.exists()
        assert _events(logs, "strategy_quarantine_request_already_quarantined")[0]["request_id"] == "q-dup"


class TestRearmRequestConsumption:
    @pytest.mark.asyncio
    async def test_a_request_for_a_strategy_with_no_live_quarantine_is_retired(
        self, tmp_path, monkeypatch, module_log_sink
    ):
        logs = module_log_sink(system_module)
        governor = _Governor(tokens={}, owned={"tok-1"})
        system = _control_plane(tmp_path, governor)
        request = _rearm(tmp_path, "r-none")
        request.path.write_text("{}")
        monkeypatch.setattr(rearm_requests, "pending", lambda base: [request])

        await system._consume_strategy_rearm_requests()

        assert governor.rearms == []
        assert not request.path.exists()
        assert _events(logs, "strategy_rearm_request_retired_no_live_quarantine")[0]["request_id"] == "r-none"

    @pytest.mark.asyncio
    async def test_a_no_quarantine_request_whose_delete_fails_stays_for_the_next_tick(
        self, tmp_path, monkeypatch, module_log_sink
    ):
        logs = module_log_sink(system_module)
        governor = _Governor(tokens={}, owned={"tok-1"})
        system = _control_plane(tmp_path, governor)
        request = _rearm(tmp_path, "r-none")
        monkeypatch.setattr(rearm_requests, "pending", lambda base: [request])
        monkeypatch.setattr(rearm_requests, "consume", mock.Mock(side_effect=OSError("EROFS")))

        await system._consume_strategy_rearm_requests()

        assert governor.rearms == []
        assert _events(logs, "strategy_rearm_request_retired_no_live_quarantine") == []
        assert len(_events(logs, "strategy_rearm_request_delete_failed")) == 1

    @pytest.mark.asyncio
    async def test_a_superseded_request_whose_delete_fails_does_not_report_it_superseded(
        self, tmp_path, monkeypatch, module_log_sink
    ):
        logs = module_log_sink(system_module)
        governor = _Governor(tokens={"R47": "tok-2"}, owned={"tok-1", "tok-2"})
        system = _control_plane(tmp_path, governor)
        request = _rearm(tmp_path, "r-old", token="tok-1")
        monkeypatch.setattr(rearm_requests, "pending", lambda base: [request])
        monkeypatch.setattr(rearm_requests, "consume", mock.Mock(side_effect=OSError("EROFS")))

        await system._consume_strategy_rearm_requests()

        assert governor.rearms == []
        assert _events(logs, "strategy_rearm_request_superseded") == []

    @pytest.mark.asyncio
    async def test_a_refused_rearm_is_not_reported_applied_and_the_next_request_is_still_served(
        self, tmp_path, monkeypatch, module_log_sink
    ):
        logs = module_log_sink(system_module)
        governor = _Governor(tokens={"R47": "tok-1", "R48": "tok-9"}, rearm_result=False)
        system = _control_plane(tmp_path, governor)
        first = _rearm(tmp_path, "r-1")
        second = _rearm(tmp_path, "r-2", strategy_id="R48", token="tok-9")
        first.path.write_text("{}")
        second.path.write_text("{}")
        monkeypatch.setattr(rearm_requests, "pending", lambda base: [first, second])

        await system._consume_strategy_rearm_requests()

        assert governor.rearms == [("R47", "tok-1", "r-1"), ("R48", "tok-9", "r-2")]
        assert _events(logs, "strategy_rearm_applied_from_operator_request") == []
        assert not first.path.exists() and not second.path.exists()

    @pytest.mark.asyncio
    async def test_a_persisted_state_is_reconciled_before_requests_are_read(self, tmp_path, monkeypatch):
        governor = _Governor()
        system = _control_plane(tmp_path, governor)
        monkeypatch.setattr(rearm_requests, "pending", lambda base: [])

        await system._consume_strategy_rearm_requests({"strategies": {"R47": {}}})

        assert governor.reconciled == [{"strategies": {"R47": {}}}]


class TestPlatformRearmDue:
    def _gated(self, **controller) -> HFTSystem:
        return _bare(
            manual_rearm_gate=object(),
            platform_degrade_controller=SimpleNamespace(**controller),
            _last_platform_rearm_request_seen=0.0,
        )

    def test_an_empty_document_is_not_a_request(self):
        system = self._gated(reduce_only_active=True)

        assert system._platform_rearm_is_due(None) is False
        assert system._platform_rearm_is_due({}) is False

    def test_a_platform_section_that_is_not_a_mapping_is_not_a_request(self):
        system = self._gated(reduce_only_active=True)

        assert system._platform_rearm_is_due({"platform": ["x"]}) is False

    def test_an_unparseable_request_time_is_treated_as_no_request(self):
        system = self._gated(reduce_only_active=True)

        assert system._platform_rearm_is_due({"platform": {"rearm_requested_at": "yesterday"}}) is False
        assert system._last_platform_rearm_request_seen == 0.0

    def test_a_request_is_consumed_exactly_once(self):
        system = self._gated(reduce_only_active=True)
        state = {"platform": {"rearm_requested_at": 100.0}}

        assert system._platform_rearm_is_due(state) is True
        assert system._platform_rearm_is_due(state) is False
        assert system._last_platform_rearm_request_seen == 100.0

    def test_a_request_while_manual_rearm_is_still_required_is_not_due(self):
        system = self._gated(reduce_only_active=True)
        state = {"platform": {"rearm_requested_at": 100.0, "manual_rearm_required": True}}

        assert system._platform_rearm_is_due(state) is False

    def test_a_request_when_the_platform_is_not_reduce_only_is_not_due(self):
        system = self._gated(reduce_only_active=False)

        assert system._platform_rearm_is_due({"platform": {"rearm_requested_at": 100.0}}) is False

    def test_a_missing_controller_is_never_due(self):
        system = _bare(manual_rearm_gate=object(), platform_degrade_controller=None)

        assert system._platform_rearm_is_due({"platform": {"rearm_requested_at": 100.0}}) is False

    def test_the_synchronous_consumer_clears_reduce_only_for_a_supplied_state(self):
        clears: list[str] = []
        system = self._gated(reduce_only_active=True, force_clear=lambda reason: clears.append(reason))
        system._read_rearm_state = mock.Mock(side_effect=AssertionError("state was supplied"))

        system._consume_platform_rearm_request({"platform": {"rearm_requested_at": 100.0}})

        assert clears == ["manual_rearm_gate"]

    def test_the_synchronous_consumer_reads_the_state_itself_when_none_is_supplied(self):
        clears: list[str] = []
        system = self._gated(reduce_only_active=True, force_clear=lambda reason: clears.append(reason))
        system._read_rearm_state = lambda: {"platform": {"rearm_requested_at": 5.0}}

        system._consume_platform_rearm_request()

        assert clears == ["manual_rearm_gate"]


class TestSupervisedServiceList:
    def _wired(self, **attrs) -> HFTSystem:
        runner = SimpleNamespace(run=lambda: None)
        values = dict(
            md_service=runner,
            recorder=runner,
            exec_service=runner,
            order_adapter=runner,
            execution_gateway=runner,
            recon_service=runner,
            strategy_runner=runner,
            risk_engine=runner,
            gateway_service=None,
            autonomy_monitor=None,
            position_stuck_monitor=None,
            _md_record_direct=True,
            _fill_record_direct=True,
            _order_record_direct=True,
            order_mode="sim",
        )
        values.update(attrs)
        return _bare(**values)

    def test_a_quote_only_engine_supervises_only_the_feed_and_the_recorder(self):
        names = [name for name, _component, _factory in self._wired(order_mode="disabled")._iter_supervised_services()]

        assert names == ["md", "recorder"]

    def test_the_position_stuck_monitor_is_supervised_when_present(self):
        monitor = SimpleNamespace(run=lambda: None)

        names = [name for name, _c, _f in self._wired(position_stuck_monitor=monitor)._iter_supervised_services()]

        assert names[-1] == "position_stuck_monitor"
        assert "risk" in names

    def test_an_engine_without_the_monitors_does_not_supervise_them(self):
        names = [name for name, _c, _f in self._wired()._iter_supervised_services()]

        assert "position_stuck_monitor" not in names
        assert "autonomy_monitor" not in names


class TestRestartBudget:
    def test_an_exhausted_budget_without_a_guard_stops_restarting_quietly(self, module_log_sink):
        logs = module_log_sink(system_module)
        started: list[str] = []
        system = _bare(
            _task_restart_until_s={},
            _task_restart_attempts={"md": 10},
            _task_restart_max_attempts=10,
            _task_restart_base_delay_s=1.0,
            _task_restart_max_delay_s=30.0,
            _task_started_at={},
            _start_service=lambda name, coro: started.append(name),
        )

        system._try_restart_service("md", "MarketDataService", lambda: None)

        assert started == []
        assert _events(logs, "Service exceeded max restart attempts — permanently stopped")[0]["attempts"] == 10

    def test_an_exhausted_budget_latches_halt_when_a_guard_exists(self):
        halts: list[str] = []
        system = _bare(
            storm_guard=SimpleNamespace(trigger_halt=halts.append),
            _task_restart_until_s={},
            _task_restart_attempts={"md": 10},
            _task_restart_max_attempts=10,
            _task_restart_base_delay_s=1.0,
            _task_restart_max_delay_s=30.0,
            _task_started_at={},
            _start_service=lambda name, coro: None,
        )

        system._try_restart_service("md", "MarketDataService", lambda: None)

        assert halts == ["Service md crash-loop: 10 restarts exceeded max"]


class TestCheckpointIdentity:
    def test_an_account_lookup_failure_leaves_the_identity_accountless(self, module_log_sink, monkeypatch):
        logs = module_log_sink(system_module)
        monkeypatch.setenv("HFT_ORDER_MODE", "sim")

        def _boom():
            raise RuntimeError("session gone")

        verifier = SimpleNamespace(identity=None)
        system = _bare(
            order_client=SimpleNamespace(get_default_account_id=_boom),
            registry=SimpleNamespace(broker_id="Shioaji"),
            checkpoint_writer=None,
            startup_verifier=verifier,
        )

        bound = system._bind_checkpoint_identity()

        assert bound is False
        assert verifier.identity == checkpoint_identity(broker_id="Shioaji", account_id="", order_mode="sim")
        assert _events(logs, "checkpoint_identity_account_lookup_failed")[0]["error"] == "session gone"
        assert _events(logs, "checkpoint_identity_account_unknown")[0]["log_level"] == "critical"

    def test_a_known_account_is_stamped_on_both_holders(self, monkeypatch):
        monkeypatch.setenv("HFT_ORDER_MODE", "sim")
        writer = SimpleNamespace(identity=None)
        verifier = SimpleNamespace(identity=None)
        system = _bare(
            order_client=SimpleNamespace(get_default_account_id=lambda: "acc-9"),
            registry=SimpleNamespace(broker_id="Shioaji"),
            checkpoint_writer=writer,
            startup_verifier=verifier,
        )

        assert system._bind_checkpoint_identity() is True
        assert writer.identity == verifier.identity
        assert writer.identity["account"] != ""


class TestAutoRecoveryHooks:
    def test_without_a_coordinator_nothing_is_started(self):
        started: list[str] = []
        system = SimpleNamespace(auto_recovery=None, _start_service=lambda name, coro: started.append(name))

        system_module._start_auto_recovery(system)

        assert started == []

    def test_a_coordinator_runs_beside_the_order_path(self):
        started: list = []
        coordinator = SimpleNamespace(run=lambda: "coro")
        system = SimpleNamespace(
            auto_recovery=coordinator, _start_service=lambda name, coro: started.append((name, coro))
        )

        system_module._start_auto_recovery(system)

        assert started == [("auto_recovery", "coro")]

    def test_arming_does_not_start_a_second_checkpoint_writer(self, monkeypatch):
        monkeypatch.setenv("HFT_CHECKPOINT_ENABLED", "1")
        started: list[str] = []
        system = SimpleNamespace(
            _auto_recovery_pending=True,
            _recovery_halted=False,
            checkpoint_writer=SimpleNamespace(run=lambda: "coro"),
            running=True,
            tasks={"checkpoint_writer": object()},
            _start_service=lambda name, coro: started.append(name),
        )

        system_module._on_auto_recovery_armed(system)

        assert system._auto_recovery_pending is False
        assert started == []

    def test_arming_starts_the_checkpoint_writer_once_the_store_matches_the_broker(self, monkeypatch):
        monkeypatch.setenv("HFT_CHECKPOINT_ENABLED", "1")
        started: list[str] = []
        system = SimpleNamespace(
            _auto_recovery_pending=True,
            _recovery_halted=False,
            checkpoint_writer=SimpleNamespace(run=lambda: "coro"),
            running=True,
            tasks={},
            _start_service=lambda name, coro: started.append(name),
        )

        system_module._on_auto_recovery_armed(system)

        assert started == ["checkpoint_writer"]

    def test_arming_after_a_recovery_halt_starts_nothing(self):
        started: list[str] = []
        system = SimpleNamespace(
            _auto_recovery_pending=True,
            _recovery_halted=True,
            checkpoint_writer=SimpleNamespace(run=lambda: "coro"),
            running=True,
            tasks={},
            _start_service=lambda name, coro: started.append(name),
        )

        system_module._on_auto_recovery_armed(system)

        assert system._auto_recovery_pending is False
        assert started == []


class TestStartServiceGauges:
    @pytest.mark.asyncio
    async def test_a_gauge_failure_does_not_stop_the_router_from_starting(self, monkeypatch):
        async def _noop() -> None:
            return None

        system = _bare(tasks={}, _task_started_at={})
        monkeypatch.setattr(MetricsRegistry, "get", mock.Mock(side_effect=RuntimeError("registry gone")))

        system._start_service("exec_router", _noop())

        assert "exec_router" in system.tasks
        await system.tasks["exec_router"]
        assert "exec_router" in system._task_started_at

    @pytest.mark.asyncio
    async def test_the_gateway_gauge_is_raised_when_the_gateway_starts(self):
        async def _noop() -> None:
            return None

        system = _bare(tasks={}, _task_started_at={})
        MetricsRegistry.get().execution_gateway_alive.set(0)

        system._start_service("exec_gateway", _noop())
        await system.tasks["exec_gateway"]

        assert MetricsRegistry.get().execution_gateway_alive._value.get() == 1

    @pytest.mark.asyncio
    async def test_other_services_leave_the_gauges_alone(self):
        async def _noop() -> None:
            return None

        system = _bare(tasks={}, _task_started_at={})
        MetricsRegistry.get().execution_router_alive.set(0)

        system._start_service("recon", _noop())
        await system.tasks["recon"]

        assert MetricsRegistry.get().execution_router_alive._value.get() == 0


class TestOrderSessionWatchdog:
    @pytest.mark.asyncio
    async def test_the_loop_checks_at_the_clamped_interval_and_survives_a_failed_check(
        self, monkeypatch, module_log_sink
    ):
        logs = module_log_sink(system_module)
        monkeypatch.setenv("HFT_ORDER_SESSION_CHECK_S", "1")
        monkeypatch.setenv("HFT_ORDER_SESSION_DOWN_THRESHOLD", "0")
        sleeps: list[float] = []
        system = _bare(running=True)

        async def _sleep(delay, *args, **kwargs):
            sleeps.append(delay)
            if len(sleeps) == 2:
                system.running = False

        monkeypatch.setattr(system_module, "asyncio", _patched_asyncio(sleep=_sleep))
        check = mock.AsyncMock(side_effect=[RuntimeError("probe failed"), "healthy"])
        system._check_order_session_once = check

        await system._order_session_watchdog()

        assert sleeps == [5.0, 5.0]
        assert [call.args for call in check.await_args_list] == [(1,), (1,)]
        assert _events(logs, "order_session_watchdog_error")[0]["error"] == "probe failed"
        assert _events(logs, "order_session_watchdog_started")[0]["threshold"] == 1

    @pytest.mark.asyncio
    async def test_a_cancelled_check_stops_the_watchdog(self, monkeypatch):
        system = _bare(running=True)

        async def _sleep(delay, *args, **kwargs):
            return None

        monkeypatch.setattr(system_module, "asyncio", _patched_asyncio(sleep=_sleep))
        system._check_order_session_once = mock.AsyncMock(side_effect=asyncio.CancelledError)

        with pytest.raises(asyncio.CancelledError):
            await system._order_session_watchdog()

    @pytest.mark.asyncio
    async def test_an_engine_without_an_order_adapter_has_no_session_to_check(self):
        system = _bare()

        assert await system._check_order_session_once(3) == "no_adapter"


class _Service:
    def __init__(self) -> None:
        self.running = True

    async def run(self) -> None:
        await asyncio.sleep(0)


def _minimal_registry(**overrides) -> SimpleNamespace:
    values = dict(
        bus=SimpleNamespace(),
        raw_queue=asyncio.Queue(),
        raw_exec_queue=asyncio.Queue(),
        risk_queue=asyncio.Queue(),
        order_queue=asyncio.Queue(),
        recorder_queue=asyncio.Queue(),
        position_store=SimpleNamespace(metadata=SimpleNamespace(contract_multiplier=lambda symbol: 10)),
        order_id_map={},
        storm_guard=SimpleNamespace(),
        md_client=SimpleNamespace(),
        order_client=SimpleNamespace(),
        client=SimpleNamespace(),
        symbol_metadata=SimpleNamespace(),
        price_scale_provider=SimpleNamespace(),
        md_service=_Service(),
        order_adapter=_Service(),
        execution_gateway=_Service(),
        exec_service=_Service(),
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


class TestMtmCalculatorInit:
    def test_a_failing_calculator_leaves_the_engine_without_marks_and_says_so(self, module_log_sink, monkeypatch):
        logs = module_log_sink(system_module)
        monkeypatch.setattr("hft_platform.execution.mtm.MarkToMarketCalculator", mock.Mock(side_effect=ValueError("x")))
        registry = _minimal_registry(md_service=SimpleNamespace(lob=object(), run=lambda: None))
        bootstrapper = SimpleNamespace(
            build=lambda: registry,
            hotpath_assembly=None,
            teardown=lambda: None,
            build_platform_degrade_inputs=lambda **kwargs: registry.platform_degrade_inputs,
        )
        with mock.patch.object(system_module, "SystemBootstrapper", return_value=bootstrapper):
            system = HFTSystem({})

        assert system._mtm_calculator is None
        assert _events(logs, "MTM calculator init failed")[0]["error"] == "x"


class TestShutdownHelpers:
    def test_a_hot_path_that_fails_to_stop_is_logged_critical_and_does_not_raise(self, module_log_sink):
        logs = module_log_sink(system_module)
        system = _bare(hotpath_assembly=SimpleNamespace(stop=mock.Mock(side_effect=RuntimeError("thread stuck"))))

        system._stop_hotpath_sync()

        entry = _events(logs, "hotpath_stop_failed")[0]
        assert (entry["log_level"], entry["error"]) == ("critical", "thread stuck")

    def test_no_hot_path_means_nothing_to_stop(self, module_log_sink):
        logs = module_log_sink(system_module)
        _bare(hotpath_assembly=None)._stop_hotpath_sync()
        assert not _events(logs, "hotpath_stop_failed")

    @pytest.mark.asyncio
    async def test_the_async_hot_path_stop_runs_the_join_off_the_loop(self):
        stops: list[str] = []
        system = _bare(hotpath_assembly=SimpleNamespace(stop=lambda: stops.append("stopped")))

        await system._stop_hotpath()

        assert stops == ["stopped"]

    @pytest.mark.asyncio
    async def test_the_async_hot_path_stop_is_a_no_op_without_an_assembly(self, module_log_sink):
        logs = module_log_sink(system_module)
        await _bare(hotpath_assembly=None)._stop_hotpath()
        assert not _events(logs, "hotpath_stop_failed")

    @pytest.mark.asyncio
    async def test_safety_dispatches_that_do_not_settle_are_reported_before_the_pool_closes(
        self, module_log_sink, monkeypatch
    ):
        logs = module_log_sink(system_module)
        monkeypatch.setattr(system_module, "_BROKER_POOL_SETTLE_TIMEOUT_S", 0.01)
        closed: list[str] = []
        hung = asyncio.create_task(asyncio.sleep(30))
        system = _bare(order_adapter=SimpleNamespace(_background_tasks={hung}))
        system._close_order_broker_pool = lambda: closed.append("closed")

        try:
            await system._settle_and_close_order_broker_pool()
        finally:
            hung.cancel()

        assert closed == ["closed"]
        assert _events(logs, "broker_safety_dispatch_unsettled_at_shutdown")[0]["count"] == 1

    @pytest.mark.asyncio
    async def test_settled_dispatches_are_not_reported(self, module_log_sink):
        logs = module_log_sink(system_module)
        closed: list[str] = []
        done = asyncio.create_task(asyncio.sleep(0))
        await done
        system = _bare(order_adapter=SimpleNamespace(_background_tasks={done}))
        system._close_order_broker_pool = lambda: closed.append("closed")

        await system._settle_and_close_order_broker_pool()

        assert closed == ["closed"]
        assert _events(logs, "broker_safety_dispatch_unsettled_at_shutdown") == []

    def test_a_loop_that_cannot_be_created_degrades_the_sync_drain_to_a_warning(self, module_log_sink, monkeypatch):
        logs = module_log_sink(system_module)
        stopped: list[str] = []
        recorder = SimpleNamespace(running=True, writer=None, _wal_first_writer=None)
        system = _bare(recorder=recorder)
        monkeypatch.setattr(
            system_module, "asyncio", _patched_asyncio(new_event_loop=mock.Mock(side_effect=RuntimeError("no loop")))
        )
        system._stop_wal_batch_timers = lambda rec: stopped.append("timers")

        system._sync_drain_recorder()

        assert stopped == ["timers"]
        assert recorder.running is False
        assert _events(logs, "Synchronous recorder drain setup failed")[0]["error"] == "no loop"

    def test_a_recorder_that_already_drained_is_not_driven_twice(self, module_log_sink):
        logs = module_log_sink(system_module)
        recorder = SimpleNamespace(_shutdown_drained=True, running=True)
        system = _bare(recorder=recorder)

        system._sync_drain_recorder()

        assert recorder.running is True
        assert _events(logs, "sync_drain_recorder_skipped_already_drained")

    def test_wal_timer_stop_failures_are_logged_for_both_writer_variants(self, module_log_sink):
        logs = module_log_sink(system_module)
        recorder = SimpleNamespace(
            writer=SimpleNamespace(_wal_batch_writer=SimpleNamespace(stop=mock.Mock(side_effect=OSError("a")))),
            _wal_first_writer=SimpleNamespace(_wal=SimpleNamespace(stop=mock.Mock(side_effect=OSError("b")))),
        )

        HFTSystem._stop_wal_batch_timers(recorder)

        assert _events(logs, "wal_batch_writer_stop_failed")[0]["error"] == "a"
        assert _events(logs, "wal_first_batch_writer_stop_failed")[0]["error"] == "b"

    def test_a_wal_first_writer_without_a_stoppable_inner_writer_does_not_hide_the_batch_writer(self):
        stops: list[str] = []
        batch = SimpleNamespace(stop=lambda: stops.append("batch"))

        HFTSystem._stop_wal_batch_timers(
            SimpleNamespace(
                writer=SimpleNamespace(_wal_batch_writer=batch), _wal_first_writer=SimpleNamespace(_wal=None)
            )
        )
        HFTSystem._stop_wal_batch_timers(
            SimpleNamespace(
                writer=SimpleNamespace(_wal_batch_writer=batch),
                _wal_first_writer=SimpleNamespace(_wal=SimpleNamespace()),
            )
        )

        assert stops == ["batch", "batch"]

    def test_both_wal_timers_are_stopped_once(self):
        stops: list[str] = []
        recorder = SimpleNamespace(
            writer=SimpleNamespace(_wal_batch_writer=SimpleNamespace(stop=lambda: stops.append("batch"))),
            _wal_first_writer=SimpleNamespace(_wal=SimpleNamespace(stop=lambda: stops.append("inner"))),
        )

        HFTSystem._stop_wal_batch_timers(recorder)

        assert stops == ["batch", "inner"]
