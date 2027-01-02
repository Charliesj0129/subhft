"""Boot hands the deal-evidence repair its parts, and the day's loss remembers which fills it counted."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from hft_platform.execution.positions import PositionStore
from hft_platform.execution.proven_repair import ProvenRepair
from hft_platform.execution.reconciliation import ReconciliationService
from hft_platform.execution.router import ExecutionRouter
from hft_platform.risk import daily_loss_state, manual_latches
from hft_platform.risk.storm_guard import StormGuard
from hft_platform.services import system as system_module
from hft_platform.services.bootstrap import SystemBootstrapper
from tests.unit.test_auto_recovery_wiring import _boot_system

SYMBOL = "TMFL6"


def _full_system(**attrs: Any) -> Any:
    system = _boot_system()
    system.order_client.get_default_account_id = lambda: "ACC"
    system.exec_service = SimpleNamespace(normalize_deal=None, submit_proven_fills=None)
    system.order_adapter = SimpleNamespace(durable_order_records=dict)
    system.recon_service = SimpleNamespace()
    for name, value in attrs.items():
        setattr(system, name, value)
    return system


def test_boot_wires_the_repair_and_the_first_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HFT_AUTO_RECOVERY_ENABLED", raising=False)
    system = _full_system()
    assert system_module._engage_auto_recovery(system, "live") is True
    repair = system.auto_recovery._repair
    assert isinstance(repair, ProvenRepair)
    assert repair._account_id() == "ACC"
    assert repair._audit_path() == manual_latches.latch_dir() / manual_latches.AUDIT_FILE
    assert system.recon_service.boot_recovery_undecided() is True
    system.auto_recovery.first_verdict_pending = False
    assert system.recon_service.boot_recovery_undecided() is False


@pytest.mark.parametrize("missing", [{"exec_service": None}, {"order_adapter": None}, {"order_client": object()}])
def test_without_one_of_its_parts_there_is_no_repair(missing: dict[str, Any]) -> None:
    assert system_module._proven_repair(_full_system(**missing)) is None


@pytest.mark.asyncio
async def test_the_periodic_check_waits_for_the_first_verdict_before_it_latches() -> None:
    guard = StormGuard()
    store = PositionStore()
    store.load_recovery("ACC", SYMBOL, 1, 1, strategy_id="r47")
    client = SimpleNamespace(get_positions=lambda: [{"code": SYMBOL, "quantity": 2}])
    with patch("hft_platform.execution.reconciliation.MetricsRegistry"):
        service = ReconciliationService(client, store, {}, guard, order_mode="live")
    undecided = True
    service.boot_recovery_undecided = lambda: undecided
    for _ in range(5):
        await service.sync_portfolio()
    assert manual_latches.active() == {}
    assert guard.position_conflict is True, "only cancels go out while it waits"
    undecided = False
    await service.sync_portfolio()
    assert manual_latches.RECONCILIATION_MISMATCH in manual_latches.active()


def _router(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> ExecutionRouter:
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup.jsonl"))
    return ExecutionRouter(MagicMock(), MagicMock(), {}, PositionStore(), lambda *_: None)


class _Validator:
    halt_triggered = False
    halt_reason = ""
    clock_suspect = False

    def __init__(self, same_day: bool = True) -> None:
        self.same_day = same_day

    def export_state(self) -> dict[str, Any]:
        return {"boundary_ns": 1, "accumulated": {}}

    def restore_state(self, _state: dict[str, Any], *, distrust_clock: bool) -> bool:
        assert not distrust_clock
        return self.same_day

    def watch_clock(self) -> None:
        return None

    def state_is_from_a_later_day(self, _state: dict[str, Any]) -> bool:
        return False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("same_day", "saved", "restored"),
    [(True, "own", True), (False, "own", True), (True, None, None), (False, None, [])],
)
async def test_the_loss_and_the_fills_in_it_are_saved_and_restored_together(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, same_day: bool, saved: Any, restored: Any
) -> None:
    monkeypatch.setenv("HFT_DAILY_LOSS_STATE_PATH", str(tmp_path / "loss.json"))
    first = _full_system(exec_service=_router(monkeypatch, tmp_path))
    first._daily_loss_validator = _Validator
    first._daily_loss_latch_published = False
    first._manual_latches_active = frozenset()
    first.exec_service._register_fill_dedup_key("key")
    counted = first.exec_service.counted_fills()
    assert len(counted) == 1
    await first._sync_manual_latches()
    document = daily_loss_state.load()
    assert document is not None and document["counted_fills"] == counted
    if saved is None:
        del document["counted_fills"]
        daily_loss_state.save(document)

    second = _full_system(exec_service=_router(monkeypatch, tmp_path / "second"))
    second._daily_loss_validator = lambda: _Validator(same_day)
    second._restore_daily_loss_state()
    assert second.exec_service.counted_fills() == (counted if restored is True else restored)


def test_the_counted_fills_are_bounded(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    from hft_platform.execution import router as router_module

    monkeypatch.setattr(router_module, "APPLIED_FILLS_MAX", 1)
    router = _router(monkeypatch, tmp_path)
    router._register_fill_dedup_key("a")
    newest = router.counted_fills()
    router._register_fill_dedup_key("b")
    assert len(router.counted_fills()) == 1 and router.counted_fills() != newest


def test_a_built_system_has_every_part(monkeypatch: pytest.MonkeyPatch) -> None:
    """The names the wiring looks up exist on the real classes."""
    from hft_platform.feed_adapter.fubon.facade import FubonClientFacade
    from hft_platform.feed_adapter.shioaji.facade import ShioajiClientFacade
    from hft_platform.order.adapter import OrderAdapter

    assert callable(OrderAdapter.durable_order_records) and callable(ShioajiClientFacade.get_default_account_id)
    assert callable(ShioajiClientFacade.list_fill_records)
    assert not hasattr(FubonClientFacade, "list_fill_records"), "Fubon's deals prove nothing yet; see the runbook"
    assert SystemBootstrapper is not None
