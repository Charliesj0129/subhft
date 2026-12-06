"""Broker aliases can identify an unambiguous recovered lot at first fill."""

import asyncio

import pytest

from hft_platform.contracts.execution import FillEvent, Side
from hft_platform.execution.positions import PositionStore
from hft_platform.risk.engine import RiskEngine
from hft_platform.strategy.runner import StrategyRunner


def _fill(side=Side.BUY):
    return FillEvent("fill", "real_account", "order", "strategy", "SYM", side, 1, 1_200_000, 5, 0, 1, 1)


@pytest.mark.parametrize("recovery_account", ["broker_alias", ""])
@pytest.mark.parametrize("recovery_strategy", ["strategy", ""])
def test_first_fill_merges_unambiguous_broker_recovery(tmp_path, monkeypatch, recovery_account, recovery_strategy):
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", lambda: None)
    store = PositionStore()
    store._recovery_broker_alias = "broker_alias"
    store.load_recovery(recovery_account, "SYM", 5, 1_000_000, 30, 7, strategy_id=recovery_strategy)
    fill = _fill()
    delta = store.on_fill(fill)
    assert delta.net_qty == 6
    assert not store._recovery_positions
    pos = store.positions["real_account:strategy:SYM"]
    assert (pos.avg_price_scaled, pos.realized_pnl_scaled, pos.fees_scaled) == (1_033_333, 30, 12)
    assert store.realized_before_fill(fill) == 30

    runner = StrategyRunner.__new__(StrategyRunner)
    runner.position_store = store
    runner._position_key_cache = {}
    risk_config = tmp_path / "risk.yaml"
    risk_config.write_text("global_defaults:\n  max_position_lots: 10\n")
    risk = RiskEngine(str(risk_config), asyncio.Queue(), asyncio.Queue(), position_provider=store)
    assert runner._build_positions_by_strategy()["strategy"]["SYM"] == 6
    assert risk._current_strategy_symbol_net_position("SYM", "strategy") == 6


def test_realized_baseline_includes_alias_recovery_before_closing_fill(monkeypatch):
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", lambda: None)
    store = PositionStore()
    store._recovery_broker_alias = "broker_alias"
    monkeypatch.setattr(store.metadata, "contract_multiplier", lambda _symbol: 1)
    store.load_recovery("broker_alias", "SYM", 5, 1_000_000, 30, 7, strategy_id="strategy")
    store.restore_portfolio_aggregates(peak_equity_scaled=30, total_realized_pnl_scaled=30)
    fill = _fill(Side.SELL)
    assert store.realized_before_fill(fill) == 30
    delta = store.on_fill(fill)
    assert (delta.net_qty, delta.realized_pnl) == (4, 200_030)
    assert store.total_pnl == 200_030


def test_alias_recovery_does_not_merge_when_matching_lots_are_ambiguous(monkeypatch):
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", lambda: None)
    store = PositionStore()
    store._recovery_broker_alias = "broker_alias"
    store.load_recovery("broker_alias", "SYM", 5, 1_000_000, strategy_id="strategy")
    store.load_recovery("other_account", "SYM", 2, 900_000, strategy_id="strategy")
    delta = store.on_fill(_fill())
    assert delta.net_qty == 1
    assert set(store._recovery_positions) == {"broker_alias:strategy:SYM", "other_account:strategy:SYM"}


def test_alias_recovery_seeding_failure_removes_consumed_recovery(monkeypatch):
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", lambda: None)
    store = PositionStore()
    store._recovery_broker_alias = "broker_alias"
    store.load_recovery("broker_alias", "SYM", 5, 1_000_000, strategy_id="strategy")
    fill = _fill()

    def fail_seed(*args):
        raise RuntimeError("seed failed")

    monkeypatch.setattr(store, "_seed_from_recovery", fail_seed)
    with pytest.raises(RuntimeError, match="seed failed"):
        store.on_fill(fill)
    assert not store._recovery_positions


def test_alias_recovery_lookup_failure_preserves_recovery(monkeypatch):
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", lambda: None)
    store = PositionStore()
    store._recovery_broker_alias = "broker_alias"
    store.load_recovery("broker_alias", "SYM", 5, 1_000_000, strategy_id="strategy")
    fill = _fill()

    def fail_lookup(*args):
        raise RuntimeError("lookup failed")

    monkeypatch.setattr(store, "_recovery_key_for", fail_lookup)
    with pytest.raises(RuntimeError, match="lookup failed"):
        store.on_fill(fill)
    assert set(store._recovery_positions) == {"broker_alias:strategy:SYM"}


def test_recovery_missing_account_is_not_treated_as_empty_account(monkeypatch):
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", lambda: None)
    store = PositionStore()
    store._recovery_broker_alias = "broker_alias"
    store.load_recovery("broker_alias", "SYM", 5, 1_000_000, strategy_id="strategy")
    del store._recovery_positions["broker_alias:strategy:SYM"]["account_id"]
    assert store.on_fill(_fill()).net_qty == 1
    assert set(store._recovery_positions) == {"broker_alias:strategy:SYM"}


def test_exact_account_recovery_precedes_alias_candidate(monkeypatch):
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", lambda: None)
    store = PositionStore()
    store._recovery_broker_alias = "broker_alias"
    store.load_recovery("broker_alias", "SYM", 5, 1_000_000, strategy_id="strategy")
    store.load_recovery("real_account", "SYM", 2, 900_000, strategy_id="strategy")
    assert store.on_fill(_fill()).net_qty == 3
    assert set(store._recovery_positions) == {"broker_alias:strategy:SYM"}


def test_alias_recovery_does_not_merge_another_strategy(monkeypatch):
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", lambda: None)
    store = PositionStore()
    store._recovery_broker_alias = "broker_alias"
    store.load_recovery("broker_alias", "SYM", 5, 1_000_000, strategy_id="other_strategy")
    assert store.on_fill(_fill()).net_qty == 1
    assert set(store._recovery_positions) == {"broker_alias:other_strategy:SYM"}
