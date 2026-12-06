import asyncio
import threading
from unittest.mock import MagicMock

import pytest

from hft_platform.execution.positions import Position, PositionStore
from hft_platform.execution.reconciliation import ReconciliationService
from hft_platform.execution.startup_recon import StartupPositionVerifier


@pytest.mark.parametrize(
    "rows",
    [
        {},
        (),
        [{"code": "TMF", "quantity": 0.5, "direction": "Long"}],
        [{"code": "TMF", "quantity": True, "direction": "Long"}],
        [{"code": "TMF", "quantity": -1, "direction": "Sell"}],
        [{"code": "TMF", "quantity": -1, "direction": "Long"}],
        [{"code": "   ", "quantity": 0}],
        [{"code": 123, "quantity": 0}],
        [
            {"code": "TMF", "quantity": 0, "position_type": "stock"},
            {"code": "TMF", "quantity": 1, "position_type": "future"},
        ],
    ],
)
@pytest.mark.asyncio
async def test_unknown_broker_snapshot_does_not_verify_flat(rows, tmp_path, monkeypatch):
    async def inline(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", inline)
    client = MagicMock()
    client.get_positions.return_value = rows
    service = ReconciliationService(client, PositionStore(), {}, MagicMock())
    service._verified_mono_ns = 1

    with pytest.raises(ValueError, match="broker position"):
        await service.sync_portfolio()
    assert service.positions_verified_mono_ns == 0

    verifier = StartupPositionVerifier(client, PositionStore(), checkpoint_path=str(tmp_path / "missing"))
    await verifier.verify()
    assert verifier.status == 3


@pytest.mark.asyncio
async def test_startup_broker_runtime_error_marks_snapshot_unknown(tmp_path, monkeypatch):
    async def inline(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", inline)
    client = MagicMock()
    client.get_positions.side_effect = RuntimeError("broker unavailable")
    verifier = StartupPositionVerifier(client, PositionStore(), checkpoint_path=str(tmp_path / "missing"))

    await verifier.verify()

    assert verifier.status == 3


@pytest.mark.asyncio
async def test_startup_fill_during_broker_fetch_never_marks_positions_verified(tmp_path, monkeypatch):
    async def inline(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", inline)
    store = PositionStore()
    client = MagicMock()

    def fetch():
        store.positions["default:strategy:TMF"] = Position(
            account_id="default", strategy_id="strategy", symbol="TMF", net_qty=1
        )
        store._fill_generation += 1
        return [{"code": "TMF", "quantity": 1, "direction": "Long"}]

    client.get_positions.side_effect = fetch
    verifier = StartupPositionVerifier(client, store, checkpoint_path=str(tmp_path / "missing"))

    await verifier.verify()

    assert verifier.status == 3


@pytest.mark.asyncio
async def test_startup_fill_during_recovery_does_not_duplicate_position(tmp_path, monkeypatch):
    async def inline(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", inline)
    store = PositionStore()
    client = MagicMock()

    def fetch():
        store.positions["default:strategy:TMF"] = Position(
            account_id="default", strategy_id="strategy", symbol="TMF", net_qty=1
        )
        store._fill_generation += 1
        return [{"code": "TMF", "quantity": 1, "direction": "Long"}]

    client.get_positions.side_effect = fetch
    verifier = StartupPositionVerifier(client, store, checkpoint_path=str(tmp_path / "missing"))

    result = await verifier.recover(trading_date="20261201")

    assert result.halted
    assert store.net_qty_for_symbol("TMF") == 1


@pytest.mark.asyncio
async def test_recovery_fill_race_does_not_overwrite_live_pnl(tmp_path, monkeypatch):
    from hft_platform.execution.checkpoint import PositionCheckpointWriter

    async def inline(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", inline)
    monkeypatch.setattr(
        PositionCheckpointWriter,
        "load_checkpoint",
        lambda _: {"trading_date": "20261201", "positions": {}, "total_realized_pnl_scaled": 100},
    )
    store = PositionStore()
    client = MagicMock()

    def fetch():
        store._fill_generation += 1
        store._total_realized_pnl_scaled = 150
        return []

    client.get_positions.side_effect = fetch
    verifier = StartupPositionVerifier(client, store, checkpoint_path=str(tmp_path / "checkpoint"))

    result = await verifier.recover(trading_date="20261201")

    assert result.halted
    assert store._total_realized_pnl_scaled == 150


@pytest.mark.asyncio
async def test_fill_waits_for_atomic_recovery_baseline(tmp_path, monkeypatch):
    from hft_platform.contracts.constants import MANUAL_STRATEGY_ID
    from hft_platform.contracts.execution import FillEvent
    from hft_platform.contracts.strategy import Side

    async def inline(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", inline)
    store = PositionStore()
    client = MagicMock()
    client.get_positions.return_value = [{"code": "2330", "quantity": 1}]
    entered = threading.Event()
    fill = FillEvent(
        fill_id="f",
        account_id="default",
        order_id="o",
        strategy_id=MANUAL_STRATEGY_ID,
        symbol="2330",
        side=Side.BUY,
        qty=1,
        price=5_000_000,
        fee=0,
        tax=0,
        ingest_ts_ns=1,
        match_ts_ns=1,
    )
    worker = threading.Thread(target=lambda: (entered.set(), store.on_fill(fill)))
    original = PositionStore.load_recovery

    def start_fill_while_loading(self, *args, **kwargs):
        assert self._fill_lock.locked()
        worker.start()
        assert entered.wait(2)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(PositionStore, "load_recovery", start_fill_while_loading)
    verifier = StartupPositionVerifier(client, store, checkpoint_path=str(tmp_path / "missing"))

    result = await verifier.recover(trading_date="20261201")
    worker.join(timeout=2)

    assert not worker.is_alive()
    assert not result.halted
    assert store.net_qty_for_symbol("2330") == 2


@pytest.mark.asyncio
async def test_opposing_accounts_are_not_verified_as_flat(tmp_path, monkeypatch):
    async def inline(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", inline)
    store = PositionStore()
    for account, qty in (("a", 1), ("b", -1)):
        store.positions[f"{account}:strategy:TMF"] = Position(
            account_id=account, strategy_id="strategy", symbol="TMF", net_qty=qty
        )
    client = MagicMock()
    client.get_positions.return_value = []
    service = ReconciliationService(client, store, {}, MagicMock())

    await service.sync_portfolio()

    assert service.positions_verified_mono_ns == 0


@pytest.mark.asyncio
async def test_startup_verifier_rejects_opposing_accounts(tmp_path, monkeypatch):
    async def inline(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", inline)
    store = PositionStore()
    for account, qty in (("a", 1), ("b", -1)):
        store.positions[f"{account}:strategy:TMF"] = Position(
            account_id=account, strategy_id="strategy", symbol="TMF", net_qty=qty
        )
    client = MagicMock()
    client.get_positions.return_value = []
    verifier = StartupPositionVerifier(client, store, checkpoint_path=str(tmp_path / "missing"))

    await verifier.verify()

    assert verifier.status == 3


@pytest.mark.asyncio
async def test_startup_verifier_rejects_fill_during_checkpoint_read(tmp_path, monkeypatch):
    from hft_platform.execution.checkpoint import PositionCheckpointWriter

    async def inline(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", inline)
    store = PositionStore()
    client = MagicMock()
    client.get_positions.return_value = []

    def load(_):
        store._fill_generation += 1
        return None

    monkeypatch.setattr(PositionCheckpointWriter, "load_checkpoint", load)
    verifier = StartupPositionVerifier(client, store, checkpoint_path=str(tmp_path / "checkpoint"))

    await verifier.verify()

    assert verifier.status == 3


def test_startup_opposing_accounts_are_not_verified_as_flat(tmp_path):
    store = PositionStore()
    verifier = StartupPositionVerifier(MagicMock(), store, checkpoint_path=str(tmp_path / "missing"))
    checkpoint = {
        "a:strategy:TMF": {"symbol": "TMF", "net_qty": 1},
        "b:strategy:TMF": {"symbol": "TMF", "net_qty": -1},
    }

    result = verifier._recover_dual(checkpoint, {}, "a")

    assert result.halted
    assert not store._recovery_positions


@pytest.mark.asyncio
async def test_startup_checkpoint_without_broker_snapshot_is_not_verified(tmp_path, monkeypatch):
    from hft_platform.execution.checkpoint import PositionCheckpointWriter

    async def inline(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", inline)
    monkeypatch.setattr(
        PositionCheckpointWriter, "load_checkpoint", lambda _: {"trading_date": "20261201", "positions": {}}
    )
    client = MagicMock()
    client.get_positions.return_value = None
    verifier = StartupPositionVerifier(client, PositionStore(), checkpoint_path=str(tmp_path / "checkpoint"))

    result = await verifier.recover(trading_date="20261201")

    assert result.halted
