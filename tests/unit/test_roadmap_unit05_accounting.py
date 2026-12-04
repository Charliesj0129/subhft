"""Selected production PositionStore accounting and capacity checks."""

from hft_platform.contracts.execution import FillEvent, Side
from hft_platform.execution.positions import PositionStore


def _fill(strategy: str, side: Side, qty: int, price: int, fee: int, tax: int) -> FillEvent:
    return FillEvent("f", "account", "order", strategy, "SYM", side, qty, price, fee, tax, 1, 1)


def test_accounting_strategy_isolation_and_all_in_fee(monkeypatch):
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", lambda: None)
    store = PositionStore()
    monkeypatch.setattr(store.metadata, "contract_multiplier", lambda _symbol: 10)
    store.on_fill(_fill("alpha", Side.BUY, 2, 1_000_000, 30, 10))
    store.on_fill(_fill("beta", Side.SELL, 1, 1_100_000, 40, 20))
    store.on_fill(_fill("alpha", Side.SELL, 1, 1_200_000, 50, 25))
    alpha = store.positions["account:alpha:SYM"]
    beta = store.positions["account:beta:SYM"]
    assert (alpha.net_qty, alpha.avg_price_scaled, alpha.realized_pnl_scaled, alpha.fees_scaled) == (
        1,
        1_000_000,
        2_000_000,
        80,
    )
    assert (beta.net_qty, beta.avg_price_scaled, beta.realized_pnl_scaled, beta.fees_scaled) == (
        -1,
        1_100_000,
        0,
        40,
    )
    assert store.total_pnl == 2_000_000


def test_position_store_ten_thousand_distinct_strategies(monkeypatch):
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", lambda: None)
    store = PositionStore()
    store._positions_max_size = 10_000
    monkeypatch.setattr(store.metadata, "contract_multiplier", lambda _symbol: 1)
    for index in range(10_000):
        store.on_fill(_fill(f"s{index}", Side.BUY, 1, 1_000_000 + index, 3, 1))
    assert len(store.positions) == 10_000
    assert all(
        (pos.net_qty, pos.avg_price_scaled, pos.fees_scaled) == (1, 1_000_000 + index, 3)
        for index in range(10_000)
        for pos in (store.positions[f"account:s{index}:SYM"],)
    )


def test_position_store_ten_thousand_distinct_strategy_accounts(monkeypatch):
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", lambda: None)
    store = PositionStore()
    store._positions_max_size = 10_000
    monkeypatch.setattr(store.metadata, "contract_multiplier", lambda _symbol: 1)
    for index in range(10_000):
        event = FillEvent(
            "f", f"account{index}", "order", f"s{index}", "SYM", Side.BUY, 1, 1_000_000 + index, 3, 1, 1, 1
        )
        store.on_fill(event)
    assert len(store.positions) == 10_000
    assert all(
        (pos.account_id, pos.strategy_id, pos.net_qty, pos.avg_price_scaled, pos.fees_scaled)
        == (f"account{index}", f"s{index}", 1, 1_000_000 + index, 3)
        for index in range(10_000)
        for pos in (store.positions[f"account{index}:s{index}:SYM"],)
    )
