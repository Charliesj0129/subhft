"""Recovered lots must never move across unverified account identities."""

from hft_platform.contracts.execution import FillEvent, Side
from hft_platform.execution.positions import PositionStore


def test_unique_recovery_lot_remains_with_its_account_on_other_account_fill(monkeypatch):
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", lambda: None)
    store = PositionStore()
    monkeypatch.setattr(store.metadata, "contract_multiplier", lambda _symbol: 1)
    store.load_recovery("account_a", "SYM", 2, 900_000, realized_pnl_scaled=30, fees_scaled=7, strategy_id="s")
    fill = FillEvent("f", "account_b", "o", "s", "SYM", Side.SELL, 1, 1_000_000, 3, 1, 1, 1)

    assert store.realized_before_fill(fill) == 0
    delta = store.on_fill(fill)
    assert (delta.net_qty, delta.realized_pnl) == (-1, 0)
    assert store._recovery_positions["account_a:s:SYM"]["net_qty"] == 2
    assert store.positions["account_b:s:SYM"].fees_scaled == 3
    assert store.net_qty_for_symbol("SYM") == 1
