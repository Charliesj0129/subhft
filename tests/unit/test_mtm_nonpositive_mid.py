"""An unavailable quote must never make a short position look profitable."""

from hft_platform.execution.mtm import MarkToMarketCalculator
from hft_platform.execution.positions import Position, PositionStore


def test_mtm_snapshot_nonpositive_mid_is_incomplete(monkeypatch):
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", lambda: None)
    store = PositionStore()
    store.positions["account:strategy:SYM"] = Position(
        "account", "strategy", "SYM", net_qty=-1, avg_price_scaled=1_000_000
    )

    for mid in (0, -1):
        snapshot = MarkToMarketCalculator(store, lambda _symbol: mid).snapshot()
        assert snapshot.unpriced == 1
        assert not snapshot.complete
        assert snapshot.total_scaled == 0
