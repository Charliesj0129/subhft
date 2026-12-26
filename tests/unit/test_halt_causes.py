"""Every HALT cause is on disk, ends on its own terms, and is not ended by a restart."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hft_platform.cli import _risk
from hft_platform.contracts.strategy import StormGuardState
from hft_platform.risk import halt_causes
from hft_platform.risk.halt_causes import AUTO, DAY_ROLL, MANUAL, POSITIONS_RECONCILED, RECONCILED, HaltCauses
from hft_platform.risk.storm_guard import StormGuard
from hft_platform.services.system import HFTSystem

QUEUE = "order_queue_full_persistent"
FOREIGN = '{"cause": "x", "reason": "r", "generation": "%s", "timestamp_ns": 1, "last_ns": 1}' % ("0" * 32)
TICKS = 3


def _causes(cooldown_ns: int = 0) -> HaltCauses:
    return HaltCauses(cooldown_ns=cooldown_ns, healthy_ticks=TICKS)


@pytest.fixture
def guard(monkeypatch: pytest.MonkeyPatch) -> StormGuard:
    monkeypatch.setenv("HFT_STORMGUARD_HALT_COOLDOWN_S", "0")
    monkeypatch.setenv("HFT_STORMGUARD_DE_ESCALATE_N", "1")
    return StormGuard()


def _tick(causes: HaltCauses, probes: dict[str, Any] | None = None, *, rolled: bool = False) -> list[str]:
    released = []
    for name, last_ns, reason, actor in causes.releasable(probes or {}, causes.sync(), lambda _ns: rolled):
        if causes.release(name, last_ns, reason=reason, actor=actor):
            released.append(name)
    return released


def _confirm(name: str) -> bool:
    token = halt_causes.stored()[name].token
    return halt_causes.confirm(name, token=token, reason="reviewed", actor="cli:op")


def _audit() -> list[dict[str, Any]]:
    path = halt_causes.cause_dir() / halt_causes.AUDIT_FILE
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize(
    ("reason", "cause", "policy"),
    [
        ("order_queue_full_persistent", "order_queue_full", AUTO),
        ("risk_queue_full_persistent", "risk_queue_full", AUTO),
        ("EventBus overflow rate: 10 in 60.0s", "event_bus_overflow", AUTO),
        ("EventBus batch overflow: consumer=x, 3 overflows, lag=9", "event_bus_overflow", AUTO),
        ("raw_queue_sustained_drops: 50 consecutive", "raw_queue_drops", AUTO),
        ("md_worker_crash: worker 1", "md_worker_crash", AUTO),
        ("RECONCILIATION_UNAVAILABLE: 5 consecutive failures", "reconciliation_unavailable", AUTO),
        ("Critical Component Crash: RiskEngine", "component_crash", AUTO),
        ("DAILY_LOSS_LIMIT_EXCEEDED", "daily_loss", DAY_ROLL),
        ("exec_overflow_startup_race", "fills_lost", RECONCILED),
        ("exec_overflow_buf_exhausted", "fills_lost", RECONCILED),
        ("exec_queue_overflow_repeated", "fills_delayed", RECONCILED),
        ("recorder_data_loss", "recorder_data_loss", MANUAL),
        ("Service order crash-loop: 10 restarts exceeded max", "other_service_order_crash_loop_10", MANUAL),
        ("something nobody planned", "other_something_nobody_planned", MANUAL),
        ("", "other", MANUAL),
    ],
)
def test_each_reason_has_one_policy_and_an_unknown_one_needs_a_person(reason: str, cause: str, policy: str) -> None:
    name = halt_causes.classify(reason)
    assert name is not None
    if not cause.startswith("other_service"):
        assert name == cause
    assert halt_causes.policy_of(name) == policy


@pytest.mark.parametrize("reason", ["KILL_SWITCH_FILE: x", "MANUAL_LATCH: daily_loss=x", "RECONCILIATION_MISMATCH: 1"])
def test_a_cause_with_its_own_durable_record_is_not_written_twice(guard: StormGuard, reason: str) -> None:
    guard.attach_halt_causes(_causes())
    guard.trigger_halt(reason)
    assert halt_causes.stored() == {}


def test_the_record_is_on_disk_before_trigger_halt_returns(guard: StormGuard) -> None:
    guard.attach_halt_causes(_causes())
    guard.trigger_halt(QUEUE)
    assert halt_causes.stored()["order_queue_full"].reason == QUEUE


def test_a_restart_restores_every_cause_and_carries_over_no_healthy_check(guard: StormGuard) -> None:
    first = _causes()
    guard.attach_halt_causes(first)
    guard.trigger_halt(QUEUE)
    guard.trigger_halt("recorder_data_loss")
    healthy = {"order_queue_full": lambda: True}
    assert [_tick(first, healthy) for _ in range(TICKS - 1)] == [[]] * (TICKS - 1)

    reborn, second = StormGuard(), _causes()
    reborn.attach_halt_causes(second)
    assert reborn.state == StormGuardState.HALT
    assert set(second.reasons()) == {"order_queue_full", "recorder_data_loss"}
    for _ in range(5):
        reborn.update()
    assert reborn.state == StormGuardState.HALT
    assert [_tick(second, healthy) for _ in range(TICKS)] == [[], [], ["order_queue_full"]]


def test_causes_end_one_by_one_and_halt_lasts_until_the_last(guard: StormGuard) -> None:
    causes = _causes()
    guard.attach_halt_causes(causes)
    guard.trigger_halt(QUEUE)
    guard.trigger_halt("something nobody planned")
    for _ in range(TICKS):
        _tick(causes, {"order_queue_full": lambda: True})
    guard.update()
    assert list(causes.reasons()) == ["other_something_nobody_planned"]
    assert guard.state == StormGuardState.HALT
    assert "other_something_nobody_planned" in guard.state_reason

    assert _confirm("other_something_nobody_planned")
    assert _tick(causes) == ["other_something_nobody_planned"]
    guard.update()
    assert guard.state == StormGuardState.NORMAL
    assert halt_causes.stored() == {}
    assert [(e["event"], e["cause"], e["actor"]) for e in _audit()] == [
        ("release", "order_queue_full", "engine:auto_release"),
        ("confirm", "other_something_nobody_planned", "cli:op"),
        ("release", "other_something_nobody_planned", "engine:confirmed"),
    ]


def _raises() -> bool:
    raise RuntimeError("cannot tell")


@pytest.mark.parametrize("probe", [None, lambda: False, lambda: 1, _raises])
def test_an_auto_cause_without_a_healthy_answer_is_held(guard: StormGuard, probe: Any) -> None:
    causes = _causes()
    guard.attach_halt_causes(causes)
    guard.trigger_halt(QUEUE)
    probes = {} if probe is None else {"order_queue_full": probe}
    assert [_tick(causes, probes) for _ in range(20)] == [[]] * 20


def test_healthy_checks_have_to_be_consecutive_and_start_after_the_cooldown(guard, monkeypatch) -> None:
    clock = {"ns": 1_000}
    monkeypatch.setattr(halt_causes.time, "monotonic_ns", lambda: clock["ns"])
    causes = _causes(cooldown_ns=500)
    guard.attach_halt_causes(causes)
    guard.trigger_halt(QUEUE)
    answers = iter([True, True, False, True, True, True])
    probes = {"order_queue_full": lambda: next(answers)}
    assert [_tick(causes, probes) for _ in range(5)] == [[]] * 5, "still cooling down: the probe is not even asked"
    clock["ns"] += 500
    assert [_tick(causes, probes) for _ in range(6)] == [[], [], [], [], [], ["order_queue_full"]]


def test_a_new_trigger_restarts_the_count(guard: StormGuard) -> None:
    causes = _causes()
    guard.attach_halt_causes(causes)
    guard.trigger_halt(QUEUE)
    healthy = {"order_queue_full": lambda: True}
    for _ in range(TICKS - 1):
        _tick(causes, healthy)
    guard.trigger_halt(QUEUE)
    assert [_tick(causes, healthy) for _ in range(TICKS)] == [[], [], ["order_queue_full"]]


def test_a_trigger_after_the_review_needs_a_new_review(guard: StormGuard) -> None:
    causes = _causes()
    guard.attach_halt_causes(causes)
    guard.trigger_halt("recorder_data_loss")
    assert _confirm("recorder_data_loss")
    guard.trigger_halt("recorder_data_loss")
    assert _tick(causes) == []
    assert _confirm("recorder_data_loss")
    assert _tick(causes) == ["recorder_data_loss"]


def test_a_trigger_between_the_decision_and_the_release_keeps_the_cause(guard, monkeypatch) -> None:
    causes = _causes()
    guard.attach_halt_causes(causes)
    guard.trigger_halt("recorder_data_loss")
    _confirm("recorder_data_loss")
    [(name, last_ns, reason, actor)] = causes.releasable({}, causes.sync(), lambda _ns: False)
    append = halt_causes.release_audit.append

    def retrigger(*args: Any, **kwargs: Any) -> None:
        append(*args, **kwargs)
        thread = threading.Thread(target=guard.trigger_halt, args=("recorder_data_loss",))
        thread.start()
        thread.join(5)

    monkeypatch.setattr(halt_causes.release_audit, "append", retrigger)
    assert causes.release(name, last_ns, reason=reason, actor=actor) is False
    causes.sync()
    assert "recorder_data_loss" in halt_causes.stored()
    assert causes.is_open()


def test_lost_fills_take_a_person_and_reconciled_positions(guard: StormGuard) -> None:
    causes = _causes()
    guard.attach_halt_causes(causes)
    guard.trigger_halt("exec_overflow_buf_exhausted")
    reconciled = {POSITIONS_RECONCILED: lambda: True}
    assert _tick(causes, reconciled) == []
    _confirm("fills_lost")
    assert _tick(causes, {POSITIONS_RECONCILED: lambda: False}) == []
    assert _tick(causes, reconciled) == ["fills_lost"]


def test_a_daily_loss_ends_at_the_day_roll_and_not_by_confirmation(guard: StormGuard) -> None:
    causes = _causes()
    guard.attach_halt_causes(causes)
    guard.trigger_halt("DAILY_LOSS_LIMIT_EXCEEDED")
    with pytest.raises(ValueError, match="trading-day roll"):
        _confirm("daily_loss")
    assert _tick(causes) == []
    assert _tick(causes, rolled=True) == ["daily_loss"]


@pytest.mark.parametrize("content", ["", "not json", "[]", '{"cause": "component_crash"}', FOREIGN])
def test_a_damaged_record_halts_and_needs_a_person_whatever_its_name(guard: StormGuard, content: str) -> None:
    directory = halt_causes.cause_dir()
    directory.mkdir(parents=True)
    (directory / "order_queue_full.json").write_text(content, encoding="utf-8")
    causes = _causes()
    guard.attach_halt_causes(causes)
    assert guard.state == StormGuardState.HALT
    assert [_tick(causes, {"order_queue_full": lambda: True}) for _ in range(9)] == [[]] * 9
    assert _confirm("order_queue_full")
    assert _tick(causes) == ["order_queue_full"]


def test_a_directory_that_cannot_be_listed_is_not_an_all_clear(guard: StormGuard) -> None:
    halt_causes.cause_dir().parent.mkdir(parents=True, exist_ok=True)
    halt_causes.cause_dir().write_text("a file, not a directory", encoding="utf-8")
    causes = _causes()
    guard.attach_halt_causes(causes)
    assert guard.state == StormGuardState.HALT
    assert list(causes.reasons()) == [halt_causes.STORE_UNREADABLE]
    assert _tick(causes) == []


def test_a_failed_write_is_retried_and_never_ends_the_cause(guard, monkeypatch) -> None:
    causes = _causes()
    guard.attach_halt_causes(causes)
    with monkeypatch.context() as broken:
        broken.setattr(halt_causes.Path, "write_text", lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk full")))
        guard.trigger_halt("recorder_data_loss")
    assert halt_causes.stored() == {}
    assert causes.is_open()
    causes.sync()
    assert "recorder_data_loss" in halt_causes.stored()


def test_a_release_that_cannot_be_audited_does_not_happen(guard, monkeypatch) -> None:
    causes = _causes()
    guard.attach_halt_causes(causes)
    guard.trigger_halt("recorder_data_loss")
    _confirm("recorder_data_loss")

    def full(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(halt_causes.release_audit, "append", full)
    with pytest.raises(OSError, match="disk full"):
        _tick(causes)
    assert causes.is_open()
    assert "recorder_data_loss" in halt_causes.stored()


def test_a_halt_before_the_store_is_attached_still_gets_its_cause(guard: StormGuard) -> None:
    guard.trigger_halt("session_lease_lost: redis")
    guard.attach_halt_causes(_causes())
    assert list(halt_causes.stored()) == ["other_session_lease_lost"]


def test_boot_recovery_opens_no_cause_but_a_fault_during_it_does(guard: StormGuard) -> None:
    causes = _causes()
    guard.attach_halt_causes(causes)
    guard.engage_boot_recovery_halt("BOOT_RECOVERY: restart")
    assert causes.reasons() == {}
    guard.trigger_halt(QUEUE)
    guard.release_boot_recovery_hold()
    guard.update()
    assert guard.state == StormGuardState.HALT


def test_unknown_reasons_cannot_fill_the_disk(guard: StormGuard) -> None:
    causes = _causes()
    guard.attach_halt_causes(causes)
    for number in range(200):
        guard.trigger_halt(f"fault {number}")
    assert len(halt_causes.stored()) < 40
    assert "other" in halt_causes.stored()


def test_an_operator_reset_does_not_end_an_open_cause(guard: StormGuard) -> None:
    guard.attach_halt_causes(_causes())
    guard.trigger_halt(QUEUE)
    guard.waive_recovery_cooldowns()
    guard.update()
    assert guard.state == StormGuardState.HALT


def test_the_cli_lists_and_confirms_a_cause(guard: StormGuard, capsys) -> None:
    guard.attach_halt_causes(_causes())
    guard.trigger_halt("recorder_data_loss")
    _risk.cmd_risk_latches(SimpleNamespace())
    shown = capsys.readouterr().out
    token = halt_causes.stored()["recorder_data_loss"].token
    assert f"recorder_data_loss: recorder_data_loss  ends=manual  token={token}" in shown

    with pytest.raises(SystemExit):
        _risk.cmd_risk_rearm(SimpleNamespace(latch="recorder_data_loss", token="stale", reason="x"))
    with pytest.raises(SystemExit):
        _risk.cmd_risk_rearm(SimpleNamespace(latch="../kill_switch", token=token, reason="x"))
    _risk.cmd_risk_rearm(SimpleNamespace(latch="recorder_data_loss", token=token, reason="wal replayed"))
    assert "CONFIRMED" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        _risk.cmd_risk_rearm(SimpleNamespace(latch="never_open", token=token, reason="x"))
    assert "No latch or halt cause" in capsys.readouterr().err


class _Task:
    def __init__(self, *, done: bool = False, error: Exception | None = None, cancelled: bool = False) -> None:
        self._done, self._error, self._cancelled = done, error, cancelled

    def done(self) -> bool:
        return self._done

    def cancelled(self) -> bool:
        return self._cancelled

    def exception(self) -> Exception | None:
        return self._error


def _queue(size: int, maxsize: int = 10) -> SimpleNamespace:
    return SimpleNamespace(qsize=lambda: size, maxsize=maxsize)


def _system(guard: StormGuard) -> HFTSystem:
    system = object.__new__(HFTSystem)
    system.storm_guard = guard
    system.bus = SimpleNamespace(_overflow_count=0)
    system.raw_queue = system.risk_queue = system.order_queue = _queue(1)
    system.gateway_service = system.intent_channel = None
    system.strategy_runner = SimpleNamespace(_queue_full_consecutive=0)
    system.md_service = SimpleNamespace(_raw_consecutive_drops=0, _md_shards=None)
    system.recon_service = SimpleNamespace(answered_recently=lambda: True, positions_reconciled=lambda: True)
    system.risk_engine = SimpleNamespace(validators=[])
    system.tasks = {}
    system._iter_supervised_services = lambda: [("risk", "RiskEngine", None), ("order", "OrderAdapter", None)]
    return system


def test_every_auto_cause_has_a_probe(guard: StormGuard) -> None:
    probes = _system(guard)._halt_cause_probes()
    auto = {name for _, name, policy in halt_causes._CAUSES if policy == AUTO}
    assert auto | {POSITIONS_RECONCILED} == set(probes)
    assert all(probe() is True for probe in probes.values())


@pytest.mark.parametrize(
    ("cause", "broken"),
    [
        ("order_queue_full", {"order_queue": _queue(6)}),
        ("risk_queue_full", {"risk_queue": _queue(6)}),
        ("risk_queue_full", {"strategy_runner": SimpleNamespace(_queue_full_consecutive=1)}),
        ("event_bus_overflow", {"bus": SimpleNamespace(_overflow_count=1)}),
        ("raw_queue_drops", {"md_service": SimpleNamespace(_raw_consecutive_drops=1)}),
        ("md_worker_crash", {"md_service": SimpleNamespace(_md_shards=SimpleNamespace(healthy=lambda: False))}),
        ("component_crash", {"tasks": {"risk": _Task(done=True)}}),
        ("component_crash", {"tasks": {"order": _Task(done=True, error=RuntimeError("x"))}}),
        ("component_crash", {"tasks": {"order": _Task(done=True, cancelled=True)}}),
    ],
)
def test_a_probe_sees_the_fault_that_raised_the_halt(guard, cause: str, broken: dict[str, Any]) -> None:
    system = _system(guard)
    for name, value in broken.items():
        setattr(system, name, value)
    assert system._halt_cause_probes()[cause]() is False


def test_a_service_halt_stopped_cleanly_is_not_a_crash(guard: StormGuard) -> None:
    system = _system(guard)
    system.tasks = {"risk": _Task(), "order": _Task(done=True)}
    assert system._supervised_services_run() is True


@pytest.mark.asyncio
async def test_the_supervisor_ends_a_cause_whose_fault_is_gone(guard, monkeypatch) -> None:
    monkeypatch.setenv(halt_causes.HEALTHY_TICKS_ENV, "2")
    system = _system(guard)
    system._attach_halt_causes()
    guard.trigger_halt(QUEUE)
    await system._sync_halt_causes()
    assert guard.halt_causes is not None and guard.halt_causes.is_open()
    await system._sync_halt_causes()
    assert not guard.halt_causes.is_open()
    guard.update()
    assert guard.state == StormGuardState.NORMAL


@pytest.mark.parametrize(("triggered_ns", "halted", "rolled"), [(5, False, True), (15, False, False), (5, True, False)])
def test_the_daily_loss_waits_for_the_validator_and_the_boundary(guard, triggered_ns, halted, rolled) -> None:
    system = _system(guard)
    validator = SimpleNamespace(halt_triggered=halted, export_state=lambda: {"boundary_ns": 10})
    system._daily_loss_validator = lambda: validator
    assert system._daily_loss_day_rolled(triggered_ns) is rolled


@pytest.mark.parametrize("raw", ["", "0", "-3", "x", "2.5"])
def test_a_bad_tick_count_falls_back_to_the_default(monkeypatch, raw: str) -> None:
    monkeypatch.setenv(halt_causes.HEALTHY_TICKS_ENV, raw)
    assert halt_causes.healthy_ticks_from_env() == halt_causes.DEFAULT_HEALTHY_TICKS


def test_unreadable_records_and_confirmations_hold_the_cause(guard: StormGuard) -> None:
    directory = halt_causes.cause_dir()
    (directory / "component_crash.json").mkdir(parents=True)
    causes = _causes()
    guard.attach_halt_causes(causes)
    guard.trigger_halt("recorder_data_loss")
    (directory / "recorder_data_loss.confirmed").write_text("not json", encoding="utf-8")
    assert halt_causes.stored()["component_crash"].token == "damaged-unreadable"
    assert _tick(causes, {"component_crash": lambda: True}) == []
    (directory / "recorder_data_loss.confirmed").write_text('{"token": "other", "actor": "x"}', encoding="utf-8")
    assert _tick(causes) == []
    assert set(causes.reasons()) == {"component_crash", "recorder_data_loss"}


def test_a_durable_write_that_fails_is_tried_again(guard, monkeypatch) -> None:
    causes = _causes()
    guard.attach_halt_causes(causes)
    guard.trigger_halt(QUEUE)
    writes: list[str] = []

    def write(path, payload) -> None:
        writes.append(path.name)
        if len(writes) == 1:
            raise OSError("disk full")
        guard.trigger_halt(QUEUE)

    monkeypatch.setattr(halt_causes, "atomic_write_json", write)
    causes.sync()
    causes.sync()
    causes.sync()
    assert writes == ["order_queue_full.json"] * 3, "a trigger during the write is not yet on disk either"


def test_a_cause_that_is_gone_is_not_released_twice(guard: StormGuard) -> None:
    causes = _causes()
    guard.attach_halt_causes(causes)
    assert causes.release("order_queue_full", 1, reason="x", actor="engine") is False


@pytest.mark.parametrize("busy", ["sync", "release"])
def test_a_trigger_is_on_disk_when_it_returns_even_while_the_supervisor_is_busy(guard, monkeypatch, busy: str) -> None:
    causes = _causes()
    guard.attach_halt_causes(causes)
    guard.trigger_halt("recorder_data_loss")
    _confirm("recorder_data_loss")
    ready = causes.releasable({}, causes.sync(), lambda _ns: False)
    seen: list[bool] = []

    def trigger_now(*_args: Any, **_kwargs: Any) -> None:
        thread = threading.Thread(target=guard.trigger_halt, args=(QUEUE,))
        thread.start()
        thread.join(5)
        seen.append("order_queue_full" in halt_causes.stored())

    if busy == "sync":
        guard.trigger_halt("recorder_data_loss")
        monkeypatch.setattr(halt_causes, "atomic_write_json", trigger_now)
        causes.sync()
    else:
        monkeypatch.setattr(halt_causes.release_audit, "append", trigger_now)
        name, last_ns, reason, actor = ready[0]
        assert causes.release(name, last_ns, reason=reason, actor=actor)
    assert seen[0] is True


def test_a_new_trigger_voids_the_confirmation_on_disk(guard: StormGuard) -> None:
    guard.attach_halt_causes(_causes())
    guard.trigger_halt("recorder_data_loss")
    _confirm("recorder_data_loss")
    guard.trigger_halt("recorder_data_loss")
    second = _causes()
    StormGuard().attach_halt_causes(second)
    assert _tick(second) == [], "a crash right after the trigger must not bring the old review back"


def test_a_record_written_meanwhile_is_not_replaced(guard: StormGuard, monkeypatch) -> None:
    causes = _causes()
    guard.attach_halt_causes(causes)
    write_text = halt_causes.Path.write_text

    def synced_first(path, *args: Any, **kwargs: Any) -> int:
        causes.sync()
        return write_text(path, *args, **kwargs)

    monkeypatch.setattr(halt_causes.Path, "write_text", synced_first)
    guard.trigger_halt(QUEUE)
    names = sorted(entry.name for entry in halt_causes.cause_dir().iterdir())
    assert names == ["order_queue_full.json"]


def test_the_crash_campaign_loses_no_cause() -> None:
    script = Path(__file__).resolve().parents[2] / "scripts/roadmap/unit08_halt_crash_campaign.py"
    done = subprocess.run([sys.executable, str(script), "--cases", "25"], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert "failed_cases=0" in done.stdout


@pytest.mark.parametrize("reason", ["md_worker_crash: worker 0", "exec_overflow_buf_exhausted"])
def test_a_trigger_while_the_cause_is_judged_is_not_released_with_it(guard: StormGuard, reason: str) -> None:
    causes = HaltCauses(cooldown_ns=0, healthy_ticks=1)
    guard.attach_halt_causes(causes)
    guard.trigger_halt(reason)
    name = halt_causes.classify(reason)
    assert name is not None
    if halt_causes.policy_of(name) == RECONCILED:
        _confirm(name)

    def probe() -> bool:
        guard.trigger_halt(reason)
        return True

    assert _tick(causes, {name: probe, POSITIONS_RECONCILED: probe}) == []
    assert name in causes.reasons()
    assert name in halt_causes.stored()


def test_an_open_cause_keeps_halt_and_starts_the_count_of_clean_ticks_again(guard) -> None:
    guard.attach_halt_causes(_causes())
    guard.trigger_halt(QUEUE)
    guard._de_escalate_count = 5
    assert guard.update() == StormGuardState.HALT
    assert guard._de_escalate_count == 0


def test_a_halt_episode_is_counted_once_however_many_causes_it_has(guard) -> None:
    guard.trigger_halt("first")
    guard.trigger_halt("second cause")
    assert guard.halt_episode == 1
    guard.state = StormGuardState.NORMAL
    guard.trigger_halt("next")
    assert guard.halt_episode == 2
