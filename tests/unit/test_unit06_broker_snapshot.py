import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hft_platform.execution.positions import PositionStore
from hft_platform.execution.reconciliation import PositionDiscrepancy, ReconciliationService
from hft_platform.execution.startup_recon import StartupPositionVerifier
from hft_platform.risk.storm_guard import StormGuard


@pytest.fixture
def inline_to_thread(monkeypatch):
    async def invoke(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", invoke)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "row",
    [{"quantity": 1}, {"code": "TMF"}, {"code": "TMF", "quantity": 1, "direction": "unknown"}],
)
async def test_invalid_broker_snapshot_never_verifies_empty(row, inline_to_thread):
    client = MagicMock()
    client.get_positions.return_value = [row]
    service = ReconciliationService(client, PositionStore(), {}, StormGuard())
    service._verified_mono_ns = 1

    with pytest.raises(ValueError, match="broker position"):
        await service.sync_portfolio()

    assert service.positions_verified_mono_ns == 0


def test_broker_snapshot_sell_direction_is_negative():
    row = SimpleNamespace(code="TMF", quantity=2, direction="Sell")
    assert ReconciliationService._build_broker_map([row]) == {"TMF": -2}


@pytest.mark.asyncio
async def test_startup_partial_snapshot_never_verifies_empty(tmp_path, inline_to_thread):
    client = MagicMock()
    client.get_positions.return_value = []
    client.account_gateway.last_positions_error = "partial snapshot"
    verifier = StartupPositionVerifier(client, PositionStore(), checkpoint_path=str(tmp_path / "missing"))

    await verifier.verify()

    assert verifier.status == 3


@pytest.mark.asyncio
async def test_auto_correction_keeps_hold_until_fresh_verification():
    guard = MagicMock()
    service = ReconciliationService(MagicMock(), PositionStore(), {}, guard)
    service._halt_triggered = True
    discrepancy = PositionDiscrepancy("TMF", 0, 1, -1, is_futures=True)

    await service._auto_correct_drift([discrepancy], {"TMF": 1})

    assert service._halt_triggered
    guard.set_reconciliation_hold.assert_not_called()


@pytest.mark.asyncio
async def test_noncomparable_snapshot_preserves_existing_hold(inline_to_thread):
    client = MagicMock()
    client.get_positions.return_value = []
    store = PositionStore()
    store.load_recovery(account_id="default", symbol="TMF", net_qty=1, avg_price_scaled=10000)
    guard = MagicMock()
    service = ReconciliationService(client, store, {}, guard, order_mode="sim")
    service.broker_zero_debounce_observations = 1
    service._halt_triggered = True
    service._drift_reduce_only = True

    await service.sync_portfolio()

    assert service._halt_triggered
    assert service.drift_reduce_only_active
    assert service.positions_verified_mono_ns == 0
    guard.set_reconciliation_hold.assert_not_called()


@pytest.mark.asyncio
async def test_auto_correction_requires_same_drift_across_observations(inline_to_thread):
    client = MagicMock()
    client.get_positions.return_value = [SimpleNamespace(code="TMF", quantity=1, direction="Long")]
    store = PositionStore()
    service = ReconciliationService(client, store, {}, MagicMock())
    service._critical_drift_debounce = 1
    service._auto_correct_after = 2

    await service.sync_portfolio()
    client.get_positions.return_value = [SimpleNamespace(code="TMF", quantity=2, direction="Long")]
    await service.sync_portfolio()

    assert not store._recovery_positions
    assert service._halt_triggered
