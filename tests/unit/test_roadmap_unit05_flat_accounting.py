"""Flat positions still carry accounting history across recovery."""

import pytest

from hft_platform.contracts.execution import FillEvent, Side
from hft_platform.execution.checkpoint import PositionCheckpointWriter
from hft_platform.execution.positions import PositionStore
from hft_platform.execution.startup_recon import StartupPositionVerifier


def _fill(side, price, fee):
    return FillEvent("f", "account", "o", "strategy", "SYM", side, 1, price, fee, 0, 1, 1)


@pytest.mark.parametrize("mode", ["checkpoint_only", "dual"])
def test_recovery_preserves_flat_position_fees_and_pnl(monkeypatch, tmp_path, mode):
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", lambda: None)
    source = PositionStore()
    monkeypatch.setattr(source.metadata, "contract_multiplier", lambda _symbol: 1)
    source.on_fill(_fill(Side.BUY, 1_000_000, 10))
    source.on_fill(_fill(Side.SELL, 1_200_000, 20))
    path = str(tmp_path / "checkpoint.json")
    PositionCheckpointWriter(source, path=path).write_checkpoint()
    checkpoint = PositionCheckpointWriter.load_checkpoint(path)
    assert checkpoint is not None

    store = PositionStore()
    monkeypatch.setattr(store.metadata, "contract_multiplier", lambda _symbol: 1)
    store.restore_portfolio_aggregates(
        peak_equity_scaled=checkpoint["peak_equity_scaled"],
        total_realized_pnl_scaled=checkpoint["total_realized_pnl_scaled"],
    )
    verifier = StartupPositionVerifier(client=None, position_store=store, order_mode="sim")
    if mode == "dual":
        result = verifier._recover_dual(checkpoint["positions"], {}, "account")
    else:
        result = verifier._recover_checkpoint_only(checkpoint["positions"], "account")

    assert result.halted is (mode == "checkpoint_only")
    store.rebank_unaccounted_realized_pnl(checkpoint["total_realized_pnl_scaled"])
    PositionCheckpointWriter(store, path=path).write_checkpoint()
    second_checkpoint = PositionCheckpointWriter.load_checkpoint(path)
    assert second_checkpoint is not None
    assert second_checkpoint["positions"]["account:strategy:SYM"]["fees_scaled"] == 30
    assert second_checkpoint["total_realized_pnl_scaled"] == 200_000

    next_fill = _fill(Side.BUY, 1_100_000, 5)
    assert store.realized_before_fill(next_fill) == 200_000
    store.on_fill(next_fill)
    pos = store.positions["account:strategy:SYM"]
    assert (pos.net_qty, pos.realized_pnl_scaled, pos.fees_scaled) == (1, 200_000, 35)
    assert store.total_pnl == 200_000


def test_flat_recovery_does_not_transfer_accounting_to_another_account(monkeypatch):
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", lambda: None)
    store = PositionStore()
    monkeypatch.setattr(store.metadata, "contract_multiplier", lambda _symbol: 1)
    store.load_recovery("other", "SYM", 0, 0, fees_scaled=30, strategy_id="strategy")
    store.on_fill(_fill(Side.BUY, 1_000_000, 5))
    assert store.positions["account:strategy:SYM"].fees_scaled == 5
    assert store._recovery_positions["other:strategy:SYM"]["fees_scaled"] == 30
