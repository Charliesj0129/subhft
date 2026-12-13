"""Flat accounting records do not compete for recovered open positions."""

import pytest

from hft_platform.contracts.execution import FillEvent, Side
from hft_platform.execution.positions import PositionStore


def _store(monkeypatch):
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", lambda: None)
    store = PositionStore()
    monkeypatch.setattr(store.metadata, "contract_multiplier", lambda _symbol: 1)
    store._recovery_broker_alias = "broker"
    return store


def _fill(account="live"):
    return FillEvent("f", account, "o", "s", "TMF", Side.SELL, 1, 1_100_000, 3, 0, 1, 1)


@pytest.mark.parametrize("owner", ["s", ""])
def test_open_broker_lot_merges_despite_other_account_flat_history(monkeypatch, owner):
    store = _store(monkeypatch)
    store.load_recovery("broker", "TMF", 2, 1_000_000, realized_pnl_scaled=50, fees_scaled=7, strategy_id=owner)
    store.load_recovery("old_account", "TMF", 0, 0, realized_pnl_scaled=80, fees_scaled=9, strategy_id="s")

    assert store.realized_before_fill(_fill()) == 50
    delta = store.on_fill(_fill())
    assert (delta.net_qty, delta.realized_pnl) == (1, 100_050)
    assert store.positions["live:s:TMF"].fees_scaled == 10
    assert store._recovery_positions["old_account:s:TMF"]["realized_pnl_scaled"] == 80
    assert store._recovery_positions["old_account:s:TMF"]["fees_scaled"] == 9
    assert store.net_qty_for_symbol("TMF") == 1


def test_two_open_candidates_remain_ambiguous_with_flat_history(monkeypatch):
    store = _store(monkeypatch)
    store.load_recovery("broker", "TMF", 2, 1_000_000, strategy_id="s")
    store.load_recovery("other", "TMF", 3, 1_000_000, strategy_id="s")
    store.load_recovery("old_account", "TMF", 0, 0, fees_scaled=9, strategy_id="s")
    assert store.realized_before_fill(_fill()) == 0
    assert store.on_fill(_fill()).net_qty == -1
    assert set(store._recovery_positions) == {"broker:s:TMF", "other:s:TMF", "old_account:s:TMF"}


class _NoScanDict(dict):
    def items(self):
        raise AssertionError("flat alias must not cause a recovery scan")


def test_flat_broker_history_is_not_transferred_or_scanned(monkeypatch):
    store = _store(monkeypatch)
    store.load_recovery("broker", "TMF", 0, 0, realized_pnl_scaled=80, fees_scaled=9, strategy_id="s")
    store._recovery_positions = _NoScanDict(store._recovery_positions)
    assert store.realized_before_fill(_fill()) == 0
    assert store.on_fill(_fill()).net_qty == -1
    assert store.positions["live:s:TMF"].fees_scaled == 3
    assert store._recovery_positions["broker:s:TMF"]["realized_pnl_scaled"] == 80
    assert store._recovery_positions["broker:s:TMF"]["fees_scaled"] == 9


def test_consumed_broker_lot_does_not_scan_remaining_recovery_on_later_fill(monkeypatch):
    store = _store(monkeypatch)
    store.load_recovery("broker", "TMF", 2, 1_000_000, strategy_id="s")
    store.load_recovery("old_account", "TMF", 0, 0, fees_scaled=9, strategy_id="s")
    assert store.on_fill(_fill()).net_qty == 1
    store._recovery_positions = _NoScanDict(store._recovery_positions)
    assert store.realized_before_fill(_fill("another")) == 0
    assert store.on_fill(_fill("another")).net_qty == -1
    assert store._recovery_positions["old_account:s:TMF"]["fees_scaled"] == 9


@pytest.mark.parametrize("account", ["broker", ""])
@pytest.mark.parametrize("owner", ["s", ""])
@pytest.mark.parametrize("side", [Side.SELL, Side.BUY])
def test_exact_flat_history_combines_with_single_open_alias(monkeypatch, account, owner, side):
    store = _store(monkeypatch)
    store.load_recovery("live", "TMF", 0, 0, realized_pnl_scaled=80, fees_scaled=9, strategy_id="s")
    store.load_recovery(account, "TMF", 2, 1_000_000, realized_pnl_scaled=50, fees_scaled=7, strategy_id=owner)
    store.restore_portfolio_aggregates(peak_equity_scaled=130, total_realized_pnl_scaled=130)
    fill = FillEvent("f", "live", "o", "s", "TMF", side, 1, 1_100_000, 3, 0, 1, 1)

    assert store.realized_before_fill(fill) == 130
    delta = store.on_fill(fill)
    expected_pnl = 100_130 if side == Side.SELL else 130
    assert (delta.net_qty, delta.realized_pnl) == (1 if side == Side.SELL else 3, expected_pnl)
    assert store.positions["live:s:TMF"].fees_scaled == 19
    assert store.total_pnl == expected_pnl
    assert store.net_qty_for_symbol("TMF") == delta.net_qty
    assert not store._recovery_positions

    assert store.realized_before_fill(fill) == expected_pnl
    store.on_fill(fill)
    assert store.positions["live:s:TMF"].fees_scaled == 22
    assert store.total_pnl == (200_130 if side == Side.SELL else 130)


@pytest.mark.parametrize("second_account", ["", "other_real"])
def test_exact_flat_history_preserves_ambiguous_open_recovery(monkeypatch, second_account):
    store = _store(monkeypatch)
    store.load_recovery("live", "TMF", 0, 0, realized_pnl_scaled=80, fees_scaled=9, strategy_id="s")
    store.load_recovery("broker", "TMF", 2, 1_000_000, realized_pnl_scaled=50, fees_scaled=7, strategy_id="s")
    store.load_recovery(second_account, "TMF", 3, 900_000, realized_pnl_scaled=20, fees_scaled=4, strategy_id="s")
    store.restore_portfolio_aggregates(peak_equity_scaled=150, total_realized_pnl_scaled=150)

    assert store.realized_before_fill(_fill()) == 80
    delta = store.on_fill(_fill())
    assert (delta.net_qty, delta.realized_pnl) == (-1, 80)
    assert store.positions["live:s:TMF"].fees_scaled == 12
    assert store.total_pnl == 150
    assert set(store._recovery_positions) == {"broker:s:TMF", f"{second_account}:s:TMF"}


def test_exact_flat_history_does_not_merge_different_real_account(monkeypatch):
    store = _store(monkeypatch)
    store.load_recovery("live", "TMF", 0, 0, realized_pnl_scaled=80, fees_scaled=9, strategy_id="s")
    store.load_recovery("other_real", "TMF", 2, 1_000_000, realized_pnl_scaled=50, fees_scaled=7, strategy_id="s")
    store.restore_portfolio_aggregates(peak_equity_scaled=130, total_realized_pnl_scaled=130)

    assert store.realized_before_fill(_fill()) == 80
    delta = store.on_fill(_fill())
    assert (delta.net_qty, delta.realized_pnl) == (-1, 80)
    assert store.positions["live:s:TMF"].fees_scaled == 12
    assert store.total_pnl == 130
    assert store._recovery_positions["other_real:s:TMF"]["net_qty"] == 2
