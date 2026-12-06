"""Net-flat broker positions can contain non-flat strategy positions."""

from datetime import date

import pytest

from hft_platform.contracts.execution import FillEvent, Side
from hft_platform.execution.positions import PositionStore
from hft_platform.execution.startup_recon import StartupPositionVerifier


@pytest.mark.parametrize("mode", ["sim", "live"])
def test_recovery_preserves_opposing_strategy_positions_when_broker_net_is_zero(monkeypatch, mode):
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", lambda: None)
    store = PositionStore()
    monkeypatch.setattr(store.metadata, "contract_multiplier", lambda _symbol: 1)
    verifier = StartupPositionVerifier(client=None, position_store=store, order_mode=mode)
    checkpoint = {
        "account:long:SYM": {"symbol": "SYM", "net_qty": 2, "avg_price_scaled": 1_000_000},
        "account:short:SYM": {"symbol": "SYM", "net_qty": -2, "avg_price_scaled": 1_100_000},
    }

    result = verifier._recover_dual(checkpoint, {}, "account")

    assert not result.halted
    if mode == "sim":
        assert [item["action"] for item in result.mismatches] == ["preserved_not_comparable"]
    assert store.net_qty_for_symbol("SYM", "long") == 2
    assert store.net_qty_for_symbol("SYM", "short") == -2
    fill = FillEvent("f", "account", "o", "long", "SYM", Side.SELL, 1, 1_200_000, 0, 0, 1, 1)
    delta = store.on_fill(fill)
    assert (delta.net_qty, delta.realized_pnl) == (1, 200_000)
    assert store.net_qty_for_symbol("SYM", "short") == -2


@pytest.mark.parametrize("mode", ["sim", "live"])
def test_recovery_halts_offsetting_expired_positions_without_settlement_proof(monkeypatch, mode):
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", lambda: None)
    store = PositionStore()
    verifier = StartupPositionVerifier(client=None, position_store=store, order_mode=mode)
    checkpoint = {
        "account:long:TMFI6": {"symbol": "TMFI6", "net_qty": 1, "avg_price_scaled": 1_000_000},
        "account:short:TMFI6": {"symbol": "TMFI6", "net_qty": -1, "avg_price_scaled": 1_100_000},
    }

    result = verifier._recover_dual(checkpoint, {}, "account", delivery_cutoff=date(2026, 9, 20))

    assert result.halted
    assert [item["action"] for item in result.mismatches] == ["halt_settlement_unproven"]
    assert store._recovery_positions == {}
