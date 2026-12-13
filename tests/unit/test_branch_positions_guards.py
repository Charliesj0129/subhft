"""Branch gaps in PositionStore and Position: guards, recovery-row handling and metric-absent paths."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import hft_platform.execution.positions as positions_module
from hft_platform.contracts.execution import FillEvent, Side
from hft_platform.execution.positions import Position, PositionStore


def _fill(**overrides: Any) -> FillEvent:
    fields: dict[str, Any] = {
        "fill_id": "F1",
        "account_id": "A1",
        "order_id": "ORD1",
        "strategy_id": "S1",
        "symbol": "TMFK6",
        "side": Side.BUY,
        "qty": 1,
        "price": 200_000_000,
        "fee": 0,
        "tax": 0,
        "ingest_ts_ns": 10_000,
        "match_ts_ns": 1_000,
    }
    fields.update(overrides)
    return FillEvent(**fields)


def _lot(symbol: str, qty: int, *, strategy: str = "S1", account: str = "A1", avg: int = 200_000_000) -> dict[str, Any]:
    return {
        "account_id": account,
        "strategy_id": strategy,
        "symbol": symbol,
        "net_qty": qty,
        "avg_price_scaled": avg,
        "realized_pnl_scaled": 0,
        "fees_scaled": 0,
    }


def test_position_update_skips_the_average_when_a_malformed_negative_quantity_nets_the_position_to_zero():
    pos = Position(account_id="A1", strategy_id="S1", symbol="TMFK6", net_qty=3, avg_price_scaled=100)

    pos.update(_fill(qty=-3, price=100))

    assert pos.net_qty == 0
    assert pos.avg_price_scaled == 100


def test_drawdown_gauge_publish_is_skipped_when_the_registry_has_no_drawdown_gauge():
    store = PositionStore()
    store.metrics = SimpleNamespace()

    result = store._publish_drawdown_gauge(0.25)

    assert result is None
    assert vars(store.metrics) == {}


def test_drawdown_gauge_publish_sets_the_gauge_when_it_exists_and_skips_without_a_registry():
    store = PositionStore()
    gauge = MagicMock()
    store.metrics = SimpleNamespace(portfolio_drawdown_pct=gauge)

    store._publish_drawdown_gauge(0.25)
    store.metrics = None
    store._publish_drawdown_gauge(0.5)

    gauge.set.assert_called_once_with(0.25)


def test_peak_rebase_at_a_new_trading_date_is_skipped_when_peak_already_equals_realized_pnl(
    monkeypatch, module_log_sink
):
    events = module_log_sink(positions_module)
    monkeypatch.setattr("hft_platform.execution.checkpoint._taifex_trading_date", lambda: "20260106")
    store = PositionStore()
    store._peak_trading_date = "20260105"
    store._peak_equity_scaled = 5_000_000
    store._total_realized_pnl_scaled = 5_000_000

    with store._fill_lock:
        store._roll_peak_equity_if_new_day_locked()

    assert store._peak_trading_date == "20260106"
    assert store._peak_equity_scaled == 5_000_000
    assert [e for e in events if e["event"] == "peak_equity_rebased_on_trading_date_rollover"] == []


def test_peak_rebase_at_a_new_trading_date_lowers_the_peak_to_realized_pnl(monkeypatch, module_log_sink):
    events = module_log_sink(positions_module)
    monkeypatch.setattr("hft_platform.execution.checkpoint._taifex_trading_date", lambda: "20260106")
    store = PositionStore()
    store._peak_trading_date = "20260105"
    store._peak_equity_scaled = 9_000_000
    store._total_realized_pnl_scaled = 5_000_000

    with store._fill_lock:
        store._roll_peak_equity_if_new_day_locked()

    assert store._peak_equity_scaled == 5_000_000
    rebased = [e for e in events if e["event"] == "peak_equity_rebased_on_trading_date_rollover"]
    assert [e["prev_peak_equity_scaled"] for e in rebased] == [9_000_000]


def test_net_qty_for_symbol_ignores_a_recovery_row_that_is_not_a_dict():
    store = PositionStore()
    store._recovery_positions["bad"] = "corrupt"
    store._recovery_positions["A1:S1:TMFK6"] = _lot("TMFK6", 2)

    assert store.net_qty_for_symbol("TMFK6") == 2
    assert store.net_qty_for_symbol("TMFK6", strategy_id="S1") == 2
    assert store.net_qty_for_symbol("TMFK6", strategy_id="S2") == 0


def test_alias_lookup_does_not_claim_a_lot_owned_by_another_strategy():
    store = PositionStore()
    store._recovery_broker_alias = "BA"
    store._recovery_positions["BA:TMFK6"] = _lot("TMFK6", 2, strategy="OTHER", account="BA")

    assert store._alias_recovery_key_for(_fill(strategy_id="S1")) is None
    assert store._alias_recovery_key_for(_fill(strategy_id="OTHER")) == "BA:TMFK6"


def test_alias_lookup_returns_nothing_when_the_matching_lot_names_no_symbol():
    store = PositionStore()
    store._recovery_broker_alias = "BA"
    lot = _lot("TMFK6", 2, strategy="", account="BA")
    del lot["symbol"]
    store._recovery_positions["BA:TMFK6"] = lot

    assert store._alias_recovery_key_for(_fill()) is None


def test_fill_is_logged_with_the_resulting_position_when_fill_logging_is_enabled(module_log_sink):
    events = module_log_sink(positions_module)
    store = PositionStore()
    store._log_fills = True

    store.on_fill(_fill(qty=2))

    processed = [e for e in events if e["event"] == "Fill processed"]
    assert [(e["key"], e["net_qty"]) for e in processed] == [("A1:S1:TMFK6", 2)]


def test_fill_is_not_logged_when_fill_logging_is_disabled(module_log_sink):
    events = module_log_sink(positions_module)
    store = PositionStore()
    store._log_fills = False

    store.on_fill(_fill(qty=2))

    assert [e for e in events if e["event"] == "Fill processed"] == []


def test_fill_updates_the_position_when_the_registry_has_no_portfolio_gauges():
    store = PositionStore()
    pnl_gauge = MagicMock()
    store.metrics = SimpleNamespace(cap_symbol=lambda symbol: symbol, position_pnl_realized=pnl_gauge)

    delta = store.on_fill(_fill(qty=2))

    assert delta.net_qty == 2
    pnl_gauge.labels.assert_called_once_with(strategy="S1", symbol="TMFK6")
    pnl_gauge.labels.return_value.set.assert_called_once_with(0)


def test_fill_publishes_the_portfolio_gauges_when_the_registry_has_them():
    store = PositionStore()
    total_gauge = MagicMock()
    drawdown_gauge = MagicMock()
    store.metrics = SimpleNamespace(
        cap_symbol=lambda symbol: symbol,
        position_pnl_realized=MagicMock(),
        portfolio_total_pnl=total_gauge,
        portfolio_drawdown_pct=drawdown_gauge,
    )

    store.on_fill(_fill(qty=2))

    total_gauge.set.assert_called_once_with(0)
    drawdown_gauge.set.assert_called_once_with(0.0)


def test_mark_to_market_tolerates_a_flat_recovery_row_that_carries_no_other_fields():
    store = PositionStore()
    store.metadata = SimpleNamespace(contract_multiplier=lambda symbol: 10)
    store._recovery_positions["A1:S1:TMFK6"] = {"net_qty": 0}
    store._recovery_positions["A1:S2:TMFJ6"] = _lot("TMFJ6", 2, strategy="S2", avg=200_000_000)

    total = store.mark_to_market({"TMFJ6": 210_000_000, "TMFK6": 300_000_000})

    assert total == (210_000_000 - 200_000_000) * 2 * 10


def test_open_position_snapshot_skips_malformed_and_flat_recovery_rows():
    store = PositionStore()
    store._recovery_positions["bad"] = "corrupt"
    store._recovery_positions["flat"] = {"net_qty": 0}
    store._recovery_positions["A1:S1:TMFK6"] = _lot("TMFK6", 2)

    snapshot = store.snapshot_open_positions()

    assert set(snapshot) == {"recovery:A1:S1:TMFK6"}
    assert snapshot["recovery:A1:S1:TMFK6"].net_qty == 2


def test_clear_symbol_positions_removes_only_the_matching_symbol_and_strategy_recovery_lots():
    store = PositionStore()
    kept_other_symbol = _lot("TMFJ6", 1, strategy="S1")
    kept_other_strategy = _lot("TMFK6", 3, strategy="S2")
    removed = _lot("TMFK6", 2, strategy="S1")
    removed["realized_pnl_scaled"] = 70_000
    store._recovery_positions["A1:S1:TMFJ6"] = kept_other_symbol
    store._recovery_positions["A1:S2:TMFK6"] = kept_other_strategy
    store._recovery_positions["A1:S1:TMFK6"] = removed

    store.clear_symbol_positions("TMFK6", strategy_id="S1")

    assert set(store._recovery_positions) == {"A1:S1:TMFJ6", "A1:S2:TMFK6"}
    assert store._evicted_realized_pnl_scaled == 70_000


def test_evicting_flat_positions_removes_nothing_when_every_position_is_open(module_log_sink):
    events = module_log_sink(positions_module)
    store = PositionStore()
    for symbol in ("TMFK6", "TMFJ6", "TMFH6"):
        store.positions[f"A1:S1:{symbol}"] = Position(
            account_id="A1", strategy_id="S1", symbol=symbol, net_qty=1, realized_pnl_scaled=5_000
        )

    result = store._evict_flat_positions()

    assert result is None
    assert len(store.positions) == 3
    assert store._evicted_realized_pnl_scaled == 0
    assert [e for e in events if e["event"] == "Evicted flat positions"] == []
