"""Recovery lots must not disappear when a live position has the same key."""

import pytest

from hft_platform.contracts.execution import FillEvent, Side
from hft_platform.execution.checkpoint import PositionCheckpointWriter
from hft_platform.execution.positions import PositionStore


def _colliding_store(monkeypatch):
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", lambda: None)
    store = PositionStore()
    monkeypatch.setattr(store.metadata, "contract_multiplier", lambda _symbol: 1)
    fill = FillEvent("f", "account", "order", "strategy", "SYM", Side.BUY, 1, 1_000_000, 0, 0, 1, 1)
    store.on_fill(fill)
    store.load_recovery("account", "SYM", 2, 900_000, strategy_id="strategy")
    return store


def test_mark_to_market_includes_recovery_with_live_key(monkeypatch):
    store = _colliding_store(monkeypatch)
    assert store.mark_to_market({"SYM": 1_100_000}) == 500_000


def test_checkpoint_rejects_duplicate_live_recovery_key_without_overwriting(monkeypatch, tmp_path):
    store = _colliding_store(monkeypatch)
    path = tmp_path / "checkpoint.json"
    path.write_text("previous checkpoint")
    writer = PositionCheckpointWriter(store, path=str(path))
    with pytest.raises(ValueError, match="recovery.*collision"):
        writer.write_checkpoint()
    assert path.read_text() == "previous checkpoint"


@pytest.mark.parametrize("mid", [0, -1])
def test_mark_to_market_ignores_nonpositive_mid_for_live_and_recovery(monkeypatch, mid):
    store = _colliding_store(monkeypatch)
    assert store.mark_to_market({"SYM": mid}) == 0


def test_ambiguous_recovery_aliases_are_not_assigned_to_first_matching_account(monkeypatch):
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", lambda: None)
    store = PositionStore()
    monkeypatch.setattr(store.metadata, "contract_multiplier", lambda _symbol: 1)
    store.load_recovery("account_a", "SYM", 2, 900_000, strategy_id="strategy")
    store.load_recovery("account_b", "SYM", 3, 950_000, strategy_id="strategy")
    fill = FillEvent("f", "account_c", "o", "strategy", "SYM", Side.SELL, 1, 1_000_000, 0, 0, 1, 1)
    assert store.realized_before_fill(fill) == 0
    delta = store.on_fill(fill)
    assert delta.net_qty == -1
    assert delta.realized_pnl == 0
    assert set(store._recovery_positions) == {"account_a:strategy:SYM", "account_b:strategy:SYM"}
