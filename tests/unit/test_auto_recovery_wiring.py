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
        startup_verifier=SimpleNamespace(keep_local_on_mismatch=False),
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
    assert system.startup_verifier.keep_local_on_mismatch is True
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
    assert system.startup_verifier.keep_local_on_mismatch is False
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


def _verifier(keep_local: bool, order_mode: str = "live") -> tuple[StartupPositionVerifier, PositionStore]:
    store = PositionStore()
    verifier = StartupPositionVerifier(
        client=_Broker(), position_store=store, checkpoint_path="", order_mode=order_mode
    )
    verifier.keep_local_on_mismatch = keep_local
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


def test_checkpoint_mismatch_halts_without_a_coordinator_to_defer_to() -> None:
    verifier, store = _verifier(False)

    result = verifier._recover_dual(_ckpt(2), {"TMFL6": 1}, "ACC", delivery_cutoff=date(2026, 1, 1))

    assert result.halted is True
    assert _recovered(store) == {}


@pytest.mark.parametrize("broker", [{"TMFL6": 1}, {"TMFL6": -1}, {"TMFL6": 3}, {}])
def test_checkpoint_mismatch_restores_the_platforms_own_lots(broker: dict[str, int]) -> None:
    """Nothing at boot proves the broker right, so its quantity is not written over the platform's."""
    verifier, store = _verifier(True)

    result = verifier._recover_dual(_ckpt(2), broker, "ACC", delivery_cutoff=date(2026, 1, 1))

    assert result.halted is False
    assert result.mismatches[0]["action"] == "kept_local_conflict"
    assert _recovered(store) == {"r47": (2, 200_000_000)}


def test_a_settled_contract_is_dropped_because_its_delivery_date_proves_it() -> None:
    verifier, store = _verifier(True)

    result = verifier._recover_dual(_ckpt(2), {}, "ACC", delivery_cutoff=date(2027, 1, 1))

    assert result.mismatches[0]["action"] == "dropped_settled"
    assert _recovered(store) == {}


def test_a_lot_outside_a_paper_platform_is_loaded_at_the_account_quantity() -> None:
    verifier, store = _verifier(True, order_mode="sim")

    result = verifier._recover_dual({}, {"TMFL6": 2}, "ACC", delivery_cutoff=date(2026, 1, 1))

    assert result.mismatches[0]["action"] == "broker_truth"
    assert store.net_qty_for_symbol("TMFL6") == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("checkpoint", [None, "not json"])
async def test_broker_lots_without_a_platform_record_are_not_adopted(tmp_path: Path, checkpoint: str | None) -> None:
    path = tmp_path / "checkpoint.json"
    if checkpoint is not None:
        path.write_text(checkpoint, encoding="utf-8")
    store = PositionStore()
    broker = SimpleNamespace(get_positions=lambda: [{"code": "TMFL6", "quantity": 1}])
    verifier = StartupPositionVerifier(
        client=broker, position_store=store, checkpoint_path=str(path), order_mode="live"
    )
    verifier.keep_local_on_mismatch = True

    result = await verifier.recover(account_id="ACC")

    assert (result.halted, result.source) == (True, "no_local_book")
    assert store.net_qty_for_symbol("TMFL6") == 0


@pytest.mark.asyncio
async def test_no_checkpoint_and_a_flat_account_is_a_first_boot(tmp_path: Path) -> None:
    broker = SimpleNamespace(get_positions=lambda: [])
    verifier = StartupPositionVerifier(
        client=broker, position_store=PositionStore(), checkpoint_path=str(tmp_path / "none.json"), order_mode="live"
    )
    verifier.keep_local_on_mismatch = True

    assert (await verifier.recover(account_id="ACC")).halted is False
