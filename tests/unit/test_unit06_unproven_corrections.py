import asyncio
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from hft_platform.contracts.constants import MANUAL_STRATEGY_ID
from hft_platform.execution.positions import PositionStore
from hft_platform.execution.reconciliation import ReconciliationService
from hft_platform.execution.startup_recon import StartupPositionVerifier


@pytest.fixture
def inline_threads(monkeypatch):
    async def inline(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", inline)


@pytest.mark.asyncio
async def test_repeated_unproven_broker_position_does_not_change_local_book(inline_threads):
    client = MagicMock()
    client.get_positions.return_value = [SimpleNamespace(code="TMF", quantity=1, direction="Long")]
    store = PositionStore()
    service = ReconciliationService(client, store, {}, MagicMock())
    service.platform_degrade_controller = MagicMock()
    service.platform_degrade_controller.enter_reduce_only_async = AsyncMock()
    service._trigger_halt = AsyncMock()
    service._critical_drift_debounce = 1
    service._auto_correct_after = 1

    await service.sync_portfolio()
    await service.sync_portfolio()

    assert store.net_qty_for_symbol("TMF") == 0
    assert service._halt_triggered


@pytest.mark.asyncio
async def test_unproven_nonplatform_flat_snapshot_does_not_delete_position(inline_threads):
    client = MagicMock()
    client.get_positions.return_value = []
    client.subscribed_codes = {"TMF"}
    client.alias_to_actual = {}
    store = PositionStore()
    store.load_recovery(
        account_id="default", symbol="OTHER", net_qty=1, avg_price_scaled=10000, strategy_id=MANUAL_STRATEGY_ID
    )
    service = ReconciliationService(client, store, {}, MagicMock())
    service.platform_degrade_controller = MagicMock()
    service.platform_degrade_controller.enter_reduce_only_async = AsyncMock()
    service._trigger_halt = AsyncMock()
    service.broker_zero_debounce_observations = 1

    await service.sync_portfolio()

    assert store.net_qty_for_symbol("OTHER") == 1
    assert service._last_discrepancies


def test_startup_unproven_minor_drift_does_not_rewrite_checkpoint(tmp_path):
    store = PositionStore()
    verifier = StartupPositionVerifier(MagicMock(), store, checkpoint_path=str(tmp_path / "missing"))
    checkpoint = {"default:strategy:2330": {"symbol": "2330", "net_qty": 1}}

    result = verifier._recover_dual(checkpoint, {"2330": 2}, "default")

    assert result.halted
    assert store.net_qty_for_symbol("2330") == 0


def test_startup_matching_net_zero_preserves_offsetting_strategy_positions(tmp_path):
    store = PositionStore()
    verifier = StartupPositionVerifier(MagicMock(), store, checkpoint_path=str(tmp_path / "missing"))
    checkpoint = {
        "default:long:TMF": {"symbol": "TMF", "net_qty": 1},
        "default:short:TMF": {"symbol": "TMF", "net_qty": -1},
    }

    result = verifier._recover_dual(checkpoint, {}, "default")

    assert not result.halted
    assert store.net_qty_for_symbol("TMF", strategy_id="long") == 1
    assert store.net_qty_for_symbol("TMF", strategy_id="short") == -1


def test_settled_sim_position_is_dropped_when_broker_is_flat(tmp_path):
    store = PositionStore()
    verifier = StartupPositionVerifier(MagicMock(), store, checkpoint_path=str(tmp_path / "missing"), order_mode="sim")
    checkpoint = {"default:strategy:TMFI6": {"symbol": "TMFI6", "net_qty": 1}}

    result = verifier._recover_dual(checkpoint, {}, "default", delivery_cutoff=date(2026, 9, 17))

    assert not result.halted
    assert [item["action"] for item in result.mismatches] == ["dropped_settled"]
    assert result.auto_corrected == 1
    assert not store._recovery_positions
