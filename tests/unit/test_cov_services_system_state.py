"""Behaviour of the HFTSystem state, latch and operator-flatten paths when their IO fails or their inputs are absent.

The boot and supervise ticks lean on the durable files in `.state/`; these tests pin what the engine does when
a write fails, a document belongs to another trading day, or a collaborator is missing, so none of those ends in a
silent release of a stop.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest import mock

import pytest

from hft_platform.contracts.strategy import IntentType
from hft_platform.execution.positions import Position
from hft_platform.observability.metrics import MetricsRegistry
from hft_platform.ops.flatten_gate import FlattenGate, FlattenStatus
from hft_platform.recorder.audit import RecorderQueueAuditWriter
from hft_platform.risk import daily_loss_state, manual_latches
from hft_platform.risk.loss_exit import LossExitController
from hft_platform.risk.storm_guard import StormGuard, StormGuardState
from hft_platform.risk.validators import DailyLossLimitValidator
from hft_platform.services import system as system_module
from hft_platform.services.system import HFTSystem

SCALE = 10_000
BID, ASK = 46_600 * SCALE, 46_602 * SCALE
NOW = 1_792_000_000_000_000_000


def _bare(**attrs) -> HFTSystem:
    system = object.__new__(HFTSystem)
    for key, value in attrs.items():
        setattr(system, key, value)
    return system


def _validator() -> DailyLossLimitValidator:
    cfg = {"global_defaults": {}, "intraday_pnl": {"hard_limit_ntd": 15000, "soft_limit_ntd": 500}}
    return DailyLossLimitValidator(cfg)


def _latch(validator: DailyLossLimitValidator, reason: str = "DAILY_LOSS_LIMIT") -> None:
    validator.halt_triggered = True
    validator._halt_reason = reason


def _with_validator(validator: DailyLossLimitValidator | None) -> HFTSystem:
    return _bare(
        storm_guard=StormGuard(),
        risk_engine=SimpleNamespace(validators=[validator] if validator is not None else []),
    )


def _events(logs: list[dict], name: str) -> list[dict]:
    return [entry for entry in logs if entry["event"] == name]


class TestAuditPersistenceWriter:
    def test_wal_first_recorder_without_a_queue_has_no_audit_sink(self, module_log_sink):
        logs = module_log_sink(system_module)
        recorder = SimpleNamespace(_mode="wal_first", queue=None, writer=object())

        sink = system_module._audit_persistence_writer_for_recorder(recorder)

        assert sink is None
        [entry] = _events(logs, "audit_writer_wal_first_queue_unavailable")
        assert entry["log_level"] == "warning"

    @pytest.mark.asyncio
    async def test_wal_first_audit_rows_ride_the_recorder_queue(self):
        queue: asyncio.Queue = asyncio.Queue()
        recorder = SimpleNamespace(_mode=SimpleNamespace(value="wal_first"), queue=queue, writer=object())

        sink = system_module._audit_persistence_writer_for_recorder(recorder)

        assert isinstance(sink, RecorderQueueAuditWriter)
        await sink.write("audit.risk_log", [{"symbol": "TMFK6"}])
        await sink.write("audit.risk_log", [])
        assert queue.qsize() == 1
        assert queue.get_nowait() == {"topic": "audit.risk_log", "data": [{"symbol": "TMFK6"}]}

    def test_any_other_recorder_mode_persists_through_the_direct_writer(self):
        writer = object()
        recorder = SimpleNamespace(_mode="direct", queue=asyncio.Queue(), writer=writer)

        assert system_module._audit_persistence_writer_for_recorder(recorder) is writer

    def test_a_recorder_without_a_mode_has_no_sink_when_it_has_no_writer(self):
        assert system_module._audit_persistence_writer_for_recorder(SimpleNamespace()) is None


class TestAuditEngineStart:
    def test_boot_row_carries_the_guard_state_name(self):
        rows: list[dict] = []
        writer = SimpleNamespace(log_guardrail_transition=rows.append)

        with mock.patch("hft_platform.recorder.audit.get_audit_writer", return_value=writer):
            HFTSystem._audit_engine_start(SimpleNamespace(state=StormGuardState.NORMAL))

        assert rows == [{"old_state": "BOOT", "new_state": "NORMAL", "reason": "engine_start"}]

    def test_a_guard_without_a_state_is_recorded_as_unknown(self):
        rows: list[dict] = []
        writer = SimpleNamespace(log_guardrail_transition=rows.append)

        with mock.patch("hft_platform.recorder.audit.get_audit_writer", return_value=writer):
            HFTSystem._audit_engine_start(None)

        assert rows[0]["new_state"] == "UNKNOWN"

    def test_an_audit_failure_never_blocks_boot(self, module_log_sink):
        logs = module_log_sink(system_module)

        with mock.patch("hft_platform.recorder.audit.get_audit_writer", side_effect=RuntimeError("no writer")):
            HFTSystem._audit_engine_start(SimpleNamespace(state=StormGuardState.NORMAL))

        [entry] = _events(logs, "audit_engine_start_failed")
        assert entry["error"] == "no writer"


class TestDailyLossValidatorLookup:
    def test_the_validator_is_found_among_other_validators(self):
        validator = _validator()
        system = _bare(risk_engine=SimpleNamespace(validators=[object(), validator]))

        assert system._daily_loss_validator() is validator

    def test_no_validator_is_none(self):
        assert _bare(risk_engine=SimpleNamespace(validators=[object()]))._daily_loss_validator() is None
        assert _bare(risk_engine=SimpleNamespace(validators=None))._daily_loss_validator() is None
        assert _bare()._daily_loss_validator() is None


class TestRestoreDailyLossState:
    def test_no_saved_document_leaves_the_validator_untouched(self, module_log_sink):
        logs = module_log_sink(system_module)
        validator = _validator()
        system = _with_validator(validator)

        system._restore_daily_loss_state()

        assert validator.halt_triggered is False
        assert system._daily_loss_latch_published is False
        assert [entry["event"] for entry in logs] == []

    def test_a_document_from_a_previous_trading_day_is_ignored(self, module_log_sink):
        logs = module_log_sink(system_module)
        validator = _validator()
        validator.record_pnl("R47", -160_000_000)
        _latch(validator)
        state = validator.export_state()
        state["boundary_ns"] -= 86_400 * 1_000_000_000
        daily_loss_state.save({"validator": state, "latch_published": True})
        fresh = _validator()
        system = _with_validator(fresh)

        system._restore_daily_loss_state()

        assert fresh.halt_triggered is False
        assert fresh.export_state()["accumulated"] == {}
        assert system._daily_loss_latch_published is False
        assert _events(logs, "daily_loss_state_from_previous_day_ignored")[0]["log_level"] == "info"
        assert _events(logs, "daily_loss_state_restored") == []

    def test_a_same_day_document_restores_the_stop_and_the_published_flag(self, module_log_sink):
        logs = module_log_sink(system_module)
        validator = _validator()
        validator.record_pnl("R47", -160_000_000)
        _latch(validator)
        daily_loss_state.save({"validator": validator.export_state(), "latch_published": True})
        fresh = _validator()
        system = _with_validator(fresh)

        system._restore_daily_loss_state()

        assert fresh.halt_triggered is True
        assert fresh.export_state()["accumulated"] == {"R47": -160_000_000}
        assert system._daily_loss_latch_published is True
        [entry] = _events(logs, "daily_loss_state_restored")
        assert entry["halt_reason"] == "DAILY_LOSS_LIMIT"

    def test_without_a_validator_nothing_is_read(self):
        system = _with_validator(None)

        with mock.patch.object(daily_loss_state, "load", side_effect=AssertionError("must not read")):
            system._restore_daily_loss_state()

        assert system._daily_loss_latch_published is False


class TestApplyManualLatches:
    def test_a_guard_without_the_gauge_still_holds_halt(self):
        guard = StormGuard()
        guard.metrics = SimpleNamespace()
        system = _bare(storm_guard=guard)

        system._apply_manual_latches({"daily_loss": "DAILY_LOSS_LIMIT"})

        assert guard.state == StormGuardState.HALT
        assert guard.manual_latch_hold is True
        assert dict(system._manual_latches_active) == {"daily_loss": "DAILY_LOSS_LIMIT"}

    def test_a_guard_already_halted_is_not_halted_again(self):
        halts: list[str] = []
        holds: list[bool] = []
        conflicts: list[tuple[str, bool]] = []
        guard = SimpleNamespace(
            state=StormGuardState.HALT,
            trigger_halt=halts.append,
            set_manual_latch_hold=holds.append,
            set_position_conflict=lambda source, active: conflicts.append((source, active)),
            metrics=None,
        )
        system = _bare(storm_guard=guard)

        system._apply_manual_latches({"reconciliation_mismatch": "drift"})

        assert halts == []
        assert holds == [True]
        assert conflicts == [("latch", True)]

    def test_the_gauge_follows_each_latch_name(self):
        values: dict[str, int] = {}

        class _Gauge:
            def labels(self, *, latch: str):
                self._latch = latch
                return self

            def set(self, value: int) -> None:
                values[self._latch] = value

        guard = StormGuard()
        guard.metrics = SimpleNamespace(manual_latch_active=_Gauge())
        system = _bare(storm_guard=guard)

        system._apply_manual_latches({"daily_loss": "x"})

        assert values["daily_loss"] == 1
        assert {name: value for name, value in values.items() if name != "daily_loss"} == {
            name: 0 for name in manual_latches.LATCH_NAMES if name != "daily_loss"
        }


class TestSyncManualLatchesFailures:
    @pytest.mark.asyncio
    async def test_a_failed_latch_write_keeps_the_in_memory_stop_and_retries_next_tick(
        self, module_log_sink, monkeypatch
    ):
        logs = module_log_sink(system_module)
        validator = _validator()
        _latch(validator)
        system = _with_validator(validator)
        real_activate = manual_latches.activate
        monkeypatch.setattr(manual_latches, "activate", mock.Mock(side_effect=OSError("EROFS")))

        await system._sync_manual_latches()

        assert system._daily_loss_latch_published is False
        assert manual_latches.active() == {}
        [entry] = _events(logs, "daily_loss_latch_write_failed")
        assert entry["error"] == "EROFS"
        assert daily_loss_state.state_path().exists()

        monkeypatch.setattr(manual_latches, "activate", real_activate)
        await system._sync_manual_latches()

        assert system._daily_loss_latch_published is True
        assert manual_latches.active() == {"daily_loss": "DAILY_LOSS_LIMIT"}
        assert system.storm_guard.state == StormGuardState.HALT

    @pytest.mark.asyncio
    async def test_a_failed_state_write_is_retried_and_does_not_block_the_latch(self, module_log_sink, monkeypatch):
        logs = module_log_sink(system_module)
        validator = _validator()
        _latch(validator)
        system = _with_validator(validator)
        real_save = daily_loss_state.save
        monkeypatch.setattr(daily_loss_state, "save", mock.Mock(side_effect=OSError("ENOSPC")))

        await system._sync_manual_latches()

        assert system._daily_loss_state_written is None
        assert not daily_loss_state.state_path().exists()
        assert manual_latches.active() == {"daily_loss": "DAILY_LOSS_LIMIT"}
        [entry] = _events(logs, "daily_loss_state_write_failed")
        assert entry["error"] == "ENOSPC"

        monkeypatch.setattr(daily_loss_state, "save", real_save)
        await system._sync_manual_latches()

        assert daily_loss_state.state_path().exists()
        assert system._daily_loss_state_written["latch_published"] is True

    @pytest.mark.asyncio
    async def test_a_failed_day_roll_release_leaves_the_latch_holding_halt(self, module_log_sink, monkeypatch):
        logs = module_log_sink(system_module)
        monkeypatch.setattr(manual_latches, "release_when", mock.Mock(side_effect=OSError("EIO")))
        manual_latches.activate(manual_latches.DAILY_LOSS, "DAILY_LOSS_LIMIT", actor="engine")

        await HFTSystem._release_daily_loss_latch_after_roll(NOW)

        assert manual_latches.active() == {"daily_loss": "DAILY_LOSS_LIMIT"}
        [entry] = _events(logs, "daily_loss_latch_release_failed")
        assert entry["error"] == "EIO"
        assert _events(logs, "daily_loss_latch_released_at_day_roll") == []

    @pytest.mark.asyncio
    async def test_a_latch_written_today_survives_the_day_roll_check(self, module_log_sink):
        logs = module_log_sink(system_module)
        manual_latches.activate(manual_latches.DAILY_LOSS, "DAILY_LOSS_LIMIT", actor="engine")

        await HFTSystem._release_daily_loss_latch_after_roll(1)

        assert manual_latches.active() == {"daily_loss": "DAILY_LOSS_LIMIT"}
        assert _events(logs, "daily_loss_latch_released_at_day_roll") == []


class _Queue:
    def __init__(self) -> None:
        self.items: list = []

    def submit_nowait(self, item) -> None:
        self.items.append(item)


def _position(strategy_id: str, symbol: str, net_qty: int) -> Position:
    return Position(
        account_id="acc", strategy_id=strategy_id, symbol=symbol, net_qty=net_qty, avg_price_scaled=46_000 * SCALE
    )


def _exit_system(*, validators=None, lob=True, positions=None, config=None) -> HFTSystem:
    cfg = config if config is not None else {"intraday_pnl": {"hard_limit_ntd": 5000, "price_scale": 10000}}
    l1 = (NOW, BID, ASK, BID + ASK, ASK - BID, 3, 3)
    positions = positions if positions is not None else {"k": _position("R47_MAKER_TMF", "TMFK6", 1)}
    return _bare(
        _loss_exit=LossExitController(),
        storm_guard=SimpleNamespace(kill_switch_hold=False),
        risk_engine=SimpleNamespace(config=cfg, validators=validators if validators is not None else []),
        md_service=SimpleNamespace(lob=SimpleNamespace(get_l1_scaled=lambda _s: l1)) if lob else SimpleNamespace(),
        position_store=SimpleNamespace(
            snapshot_open_positions=lambda: dict(positions),
            metadata=SimpleNamespace(contract_multiplier=lambda _s: 10, tick_size_scaled=lambda _s: SCALE),
        ),
        risk_queue=_Queue(),
        order_adapter=SimpleNamespace(live_orders={}),
        recon_service=SimpleNamespace(positions_verified_mono_ns=0, check_interval_s=5.0),
    )


def _run_exit(system: HFTSystem) -> list:
    with mock.patch("hft_platform.core.timebase.now_ns", return_value=NOW):
        system._run_loss_exit()
    return system.risk_queue.items


class TestRunLossExitInputs:
    def test_without_a_book_nothing_is_planned(self):
        system = _exit_system(lob=False)
        system._loss_exit = SimpleNamespace(plan=mock.Mock(side_effect=AssertionError("must not plan")))

        assert _run_exit(system) == []

    def test_unrelated_validators_do_not_hide_the_daily_stop(self):
        validator = DailyLossLimitValidator({"intraday_pnl": {"hard_limit_ntd": 5000, "price_scale": 10000}}, None)
        validator.halt_triggered = True
        system = _exit_system(validators=[object(), validator])

        [intent] = _run_exit(system)

        assert (intent.intent_type, intent.symbol, intent.reason) == (
            IntentType.FORCE_FLAT,
            "TMFK6",
            "loss_exit:daily_loss_halt",
        )

    def test_a_flat_position_is_not_closed_again(self):
        system = _exit_system(positions={"k": _position("R47_MAKER_TMF", "TMFK6", 0)})

        assert _run_exit(system) == []


class TestKillSwitchGauge:
    def test_a_gauge_failure_does_not_stop_a_verified_exit(self, module_log_sink, monkeypatch):
        logs = module_log_sink(system_module)
        system = _exit_system()
        system._kill_switch_actor = "cli"
        system.recon_service = SimpleNamespace(positions_verified_mono_ns=time.monotonic_ns(), check_interval_s=5.0)
        monkeypatch.setattr(MetricsRegistry, "get", mock.Mock(side_effect=RuntimeError("registry gone")))

        may_flatten = system._kill_switch_may_flatten(True)

        assert may_flatten is True
        [entry] = _events(logs, "kill_switch_flatten_blocked_gauge_failed")
        assert entry["error"] == "registry gone"

    def test_an_unverified_book_is_reported_blocked_once_and_not_flattened(self, module_log_sink):
        logs = module_log_sink(system_module)
        system = _exit_system()
        system._kill_switch_actor = "cli"

        first = system._kill_switch_may_flatten(True)
        second = system._kill_switch_may_flatten(True)

        assert (first, second) == (False, False)
        [entry] = _events(logs, "kill_switch_flatten_blocked")
        assert entry["actor"] == "cli"
        assert entry["verified_age_s"] is None
        assert MetricsRegistry.get().kill_switch_flatten_blocked._value.get() == 1


class TestOperatorFlattenEdges:
    def test_a_flat_position_is_not_part_of_the_platform_net(self):
        positions = {
            "a": _position("R47_MAKER_TMF", "TMFK6", 0),
            "b": _position("R47_MAKER_TMF", "TMFL6", -2),
            "c": _position("OTHER", "TMFL6", 1),
        }
        system = _exit_system(positions=positions)

        assert system._platform_net_by_symbol() == {"TMFL6": -1}

    @pytest.mark.asyncio
    async def test_a_finished_request_is_left_alone(self, tmp_path):
        gate = FlattenGate(path=tmp_path / "flatten_request.json")
        gate.submit(scope="all", deadline_s=60)
        gate.claim()
        gate.complete(0, 0, 0, [], request_id=gate.read_request().initiated_ns)
        system = _exit_system()
        system._flatten_gate = gate

        await system._sync_operator_flatten()

        assert gate.read_request().status == FlattenStatus.COMPLETED
        assert dict(system._operator_flatten_initial) == {}

    @pytest.mark.asyncio
    async def test_a_request_another_engine_claimed_first_is_not_worked(self):
        claims: list[int] = []

        def _claim():
            claims.append(1)

        gate = SimpleNamespace(
            read_request=lambda: SimpleNamespace(status=FlattenStatus.PENDING),
            claim=_claim,
        )
        system = _exit_system()
        system._flatten_gate = gate

        await system._sync_operator_flatten()

        assert claims == [1]
        assert dict(system._operator_flatten_initial) == {}
        assert system._operator_flatten_deadline_ns == 0
