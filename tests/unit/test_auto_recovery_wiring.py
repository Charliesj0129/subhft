"""Wiring of automatic restart recovery into boot, startup recovery and checkpoints.

``HFTSystem.run`` engages the boot HALT before the order session logs in,
hands the coordinator to the order path after exec_router, defers every
checkpoint write until the store is confirmed against the broker, and lets
``StartupPositionVerifier`` resolve a checkpoint/broker mismatch to the broker
quantity instead of latching the kill switch.
"""

from __future__ import annotations

import asyncio
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hft_platform.contracts.strategy import StormGuardState
from hft_platform.execution.positions import PositionStore
from hft_platform.execution.startup_recon import StartupPositionVerifier
from hft_platform.risk.storm_guard import StormGuard
from hft_platform.services import system as system_module
from hft_platform.services.system import HFTSystem

SYSTEM_SRC = Path(__file__).resolve().parents[2] / "src" / "hft_platform" / "services" / "system.py"


class _Writer:
    def __init__(self) -> None:
        self.writes = 0

    def write_checkpoint(self) -> None:
        self.writes += 1

    async def run(self) -> None:
        return None


class _Broker:
    api = object()

    def list_open_orders(self) -> list[Any]:
        return []

    def cancel_order(self, trade: Any) -> None:
        return None

    def get_positions(self) -> list[Any]:
        return []


def _system(**attrs: Any) -> HFTSystem:
    system = object.__new__(HFTSystem)
    system._recovery_halted = False
    system._auto_recovery_pending = False
    system._halt_checkpoint_written = False
    system.checkpoint_writer = None
    system.running = True
    system.tasks = {}
    started: list[str] = []

    def _start_service(name: str, coro: Any) -> None:
        started.append(name)
        coro.close()

    system._start_service = _start_service
    system.started = started
    for key, value in attrs.items():
        setattr(system, key, value)
    return system


def _boot_system() -> HFTSystem:
    return _system(
        storm_guard=StormGuard(),
        order_client=_Broker(),
        position_store=PositionStore(),
        startup_verifier=SimpleNamespace(broker_is_truth=False),
        registry=SimpleNamespace(account_id="ACC", broker_id="shioaji"),
        raw_exec_queue=asyncio.Queue(),
        strategy_runner=SimpleNamespace(strategies=[]),
        auto_recovery=None,
    )


def test_engage_boots_into_held_halt_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HFT_AUTO_RECOVERY_ENABLED", raising=False)
    system = _boot_system()

    assert system_module._engage_auto_recovery(system, "live") is True

    assert system.storm_guard.state == StormGuardState.HALT
    assert system.storm_guard.boot_recovery_hold is True
    assert system.startup_verifier.broker_is_truth is True
    assert system._auto_recovery_pending is True
    assert system.auto_recovery is not None


def test_engage_binds_the_coordinator_to_the_order_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HFT_AUTO_RECOVERY_ENABLED", raising=False)
    system = _boot_system()
    bound: list[Any] = []
    system.order_adapter = SimpleNamespace(set_restart_recovery=bound.append)

    assert system_module._engage_auto_recovery(system, "live") is True

    assert bound == [system.auto_recovery]


def test_engage_disabled_keeps_legacy_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_AUTO_RECOVERY_ENABLED", "0")
    system = _boot_system()

    assert system_module._engage_auto_recovery(system, "live") is False

    assert system.storm_guard.state == StormGuardState.NORMAL
    assert system.startup_verifier.broker_is_truth is False
    assert system._auto_recovery_pending is False


def test_start_auto_recovery_starts_the_coordinator_service(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HFT_AUTO_RECOVERY_ENABLED", raising=False)
    system = _boot_system()
    system_module._engage_auto_recovery(system, "live")

    system_module._start_auto_recovery(system)

    assert system.started == ["auto_recovery"]


def test_armed_callback_starts_the_deferred_checkpoint_writer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HFT_CHECKPOINT_ENABLED", raising=False)
    system = _system(checkpoint_writer=_Writer(), _auto_recovery_pending=True)

    system_module._on_auto_recovery_armed(system)

    assert system._auto_recovery_pending is False
    assert system.started == ["checkpoint_writer"]


def test_armed_callback_after_legacy_recovery_halt_starts_nothing() -> None:
    system = _system(checkpoint_writer=_Writer(), _auto_recovery_pending=True, _recovery_halted=True)

    system_module._on_auto_recovery_armed(system)

    assert system.started == []


def test_final_checkpoint_skipped_while_recovery_pending() -> None:
    writer = _Writer()
    system = _system(checkpoint_writer=writer, _auto_recovery_pending=True)

    system._write_final_checkpoint()

    assert writer.writes == 0


def test_halt_entry_checkpoint_skipped_while_recovery_pending() -> None:
    writer = _Writer()
    system = _system(checkpoint_writer=writer, _auto_recovery_pending=True)

    system._write_halt_entry_checkpoint()

    assert writer.writes == 0
    assert system._halt_checkpoint_written is False


def test_full_auto_recovery_from_boot_engage_to_rearm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HFT_AUTO_RECOVERY_ENABLED", raising=False)
    monkeypatch.setenv("HFT_STORMGUARD_HALT_COOLDOWN_S", "0")
    monkeypatch.setenv("HFT_STORMGUARD_DE_ESCALATE_N", "1")
    system = _boot_system()
    system_module._engage_auto_recovery(system, "live")
    clock = {"ns": 0}

    async def _fake_sleep(seconds: float) -> None:
        clock["ns"] += int(seconds * 1_000_000_000)

    system.auto_recovery._sleep = _fake_sleep
    system.auto_recovery._clock_ns = lambda: clock["ns"]

    result = asyncio.run(system.auto_recovery.run())

    assert result.armed
    assert system._auto_recovery_pending is False
    system.storm_guard.update()
    assert system.storm_guard.state == StormGuardState.NORMAL


def test_boot_order_engage_before_login_and_coordinator_after_exec_router() -> None:
    source = SYSTEM_SRC.read_text()
    run_body = source[source.index("    async def run(self):") :]
    engage = run_body.index("_engage_auto_recovery(self, order_mode)")
    login = run_body.index("self.order_client.login")
    exec_router = run_body.index('_start_service("exec_router"')
    start = run_body.index("_start_auto_recovery(self)")

    assert engage < login
    assert exec_router < start


def _verifier(broker_is_truth: bool) -> tuple[StartupPositionVerifier, PositionStore]:
    store = PositionStore()
    verifier = StartupPositionVerifier(client=_Broker(), position_store=store, checkpoint_path="", order_mode="live")
    verifier.broker_is_truth = broker_is_truth
    return verifier, store


def _ckpt(qty: int) -> dict[str, dict[str, Any]]:
    return {
        "ACC:r47:TMFL6": {
            "symbol": "TMFL6",
            "net_qty": qty,
            "avg_price_scaled": 200_000_000,
            "account_id": "ACC",
            "strategy_id": "r47",
        }
    }


def _recovered(store: PositionStore) -> dict[str, tuple[int, int]]:
    return {
        pos.strategy_id: (pos.net_qty, pos.avg_price_scaled)
        for pos in store.snapshot_open_positions().values()
        if pos.symbol == "TMFL6"
    }


def test_checkpoint_mismatch_halts_without_broker_truth() -> None:
    verifier, store = _verifier(False)

    result = verifier._recover_dual(_ckpt(2), {"TMFL6": 1}, "ACC", delivery_cutoff=date(2026, 1, 1))

    assert result.halted is True
    assert _recovered(store) == {}


def test_checkpoint_mismatch_takes_broker_quantity_keeping_basis_same_side() -> None:
    verifier, store = _verifier(True)

    result = verifier._recover_dual(_ckpt(2), {"TMFL6": 1}, "ACC", delivery_cutoff=date(2026, 1, 1))

    assert result.halted is False
    assert result.auto_corrected == 1
    assert result.mismatches[0]["action"] == "broker_truth"
    assert _recovered(store) == {"r47": (1, 200_000_000)}


def test_checkpoint_mismatch_side_flip_gets_unknown_basis() -> None:
    verifier, store = _verifier(True)

    result = verifier._recover_dual(_ckpt(1), {"TMFL6": -1}, "ACC", delivery_cutoff=date(2026, 1, 1))

    assert result.halted is False
    assert _recovered(store) == {"r47": (-1, -1)}


def test_checkpoint_mismatch_growth_gets_unknown_basis() -> None:
    verifier, store = _verifier(True)

    verifier._recover_dual(_ckpt(1), {"TMFL6": 2}, "ACC", delivery_cutoff=date(2026, 1, 1))

    assert _recovered(store) == {"r47": (2, -1)}
