"""Position book: one-lot flips, incomplete recovered entries, resets and evictions."""

from __future__ import annotations

import pytest

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import Side
from hft_platform.execution.positions import Position, PositionStore

SYMBOL = "TMFR1"


class _Metadata:
    def contract_multiplier(self, _symbol: str) -> int:
        return 10


@pytest.fixture
def store() -> PositionStore:
    book = PositionStore()
    book.metadata = _Metadata()
    return book


def _fill(side: Side, qty: int, price: int = 100, account: str = "A") -> FillEvent:
    return FillEvent(
        fill_id="f",
        account_id=account,
        order_id="o",
        strategy_id="S",
        symbol=SYMBOL,
        side=side,
        qty=qty,
        price=price,
        fee=0,
        tax=0,
        ingest_ts_ns=1,
        match_ts_ns=1,
    )


def _recovered(**fields) -> dict:
    entry = {"account_id": "A", "strategy_id": "S", "symbol": SYMBOL, "net_qty": 2, "avg_price_scaled": 100}
    entry.update(realized_pnl_scaled=0, fees_scaled=0)
    entry.update(fields)
    return {name: value for name, value in entry.items() if value is not ...}


@pytest.mark.parametrize("side", [Side.BUY, Side.SELL])
@pytest.mark.parametrize(("qty", "net", "avg"), [(1, 1, 100), (2, 0, 0), (3, -1, 130)])
def test_average_price_after_a_close_a_flat_and_a_one_lot_flip(side, qty, net, avg) -> None:
    opened = 1 if side == Side.BUY else -1
    position = Position("A", "S", SYMBOL, net_qty=2 * opened, avg_price_scaled=100)
    position.update(_fill(Side.SELL if side == Side.BUY else Side.BUY, qty, price=130))
    assert (position.net_qty, position.avg_price_scaled) == (net * opened, avg)


@pytest.mark.parametrize("side", [Side.BUY, Side.SELL])
@pytest.mark.parametrize("missing", [..., None, 0])
def test_an_incomplete_recovered_entry_carries_no_realized_pnl(store, side, missing) -> None:
    store._recovery_positions["A:X:OTHER"] = _recovered(strategy_id="X", symbol="OTHER", realized_pnl_scaled=missing)
    store.on_fill(_fill(side, 1))
    assert store.total_pnl == 0
    assert store.rebank_unaccounted_realized_pnl(500) == 500
    store._recovery_positions[f"A2:S:{SYMBOL}"] = _recovered(realized_pnl_scaled=missing)
    assert store.realized_before_fill(_fill(side, 1, account="A2")) == 0
    store.clear_symbol_positions("OTHER")
    assert store._evicted_realized_pnl_scaled == 500


@pytest.mark.parametrize(("key", "net"), [(SYMBOL, 2), (f"A:S:{SYMBOL}", 2), ("A:S:OTHER", 0)])
def test_a_recovered_entry_without_a_symbol_is_named_by_its_key(store, key, net) -> None:
    store._recovery_positions[key] = _recovered(symbol=...)
    assert store.net_qty_for_symbol(SYMBOL) == net
    assert store.snapshot_open_positions()[f"recovery:{key}"].symbol == key.rsplit(":", 1)[-1]


@pytest.mark.parametrize("missing", [..., 0])
def test_a_recovered_entry_without_a_quantity_is_flat(store, missing) -> None:
    store._recovery_positions[f"A:S:{SYMBOL}"] = _recovered(net_qty=missing)
    assert store.net_qty_for_symbol(SYMBOL) == 0
    assert store.snapshot_open_positions() == {}


def test_a_position_without_a_quantity_is_flat(store) -> None:
    class Bare:
        symbol = SYMBOL

    class Empty(Bare):
        net_qty = None

    store.positions = {"a": Bare(), "b": Empty()}
    assert store.net_qty_for_symbol(SYMBOL) == 0


@pytest.mark.parametrize(
    ("realized", "fees", "strategy", "kept"),
    [(0, 0, "S", False), (7, 0, "", False), (1, 0, "S", True), (0, 1, "S", True)],
)
def test_a_flat_lot_is_recovered_only_for_its_own_history(store, realized, fees, strategy, kept) -> None:
    store.load_recovery("A", SYMBOL, 0, 0, realized, fees, strategy)
    assert bool(store._recovery_positions) is kept


@pytest.mark.parametrize(("recovered", "basis"), [(0, 0), (1, 1), (-1, 130)])
def test_only_a_negative_cost_basis_is_unknown(store, recovered, basis) -> None:
    store.load_recovery("A", SYMBOL, 2, recovered, strategy_id="S")
    store.on_fill(_fill(Side.SELL, 1, price=130))
    assert store.total_pnl == (130 - basis) * 10


def test_each_fill_advances_the_generation_by_one(store) -> None:
    store.on_fill(_fill(Side.BUY, 1))
    store.on_fill(_fill(Side.BUY, 1))
    assert store.fill_generation == 2


def test_a_fill_carries_no_unrealized_pnl(store) -> None:
    assert store.on_fill(_fill(Side.BUY, 1)).unrealized_pnl == 0


ALIAS_FILL = _fill(Side.SELL, 1, price=130, account="NEW")


@pytest.mark.parametrize("missing", [..., None, 0])
def test_flat_history_without_amounts_adds_nothing_to_the_aliased_lot(store, missing) -> None:
    store._recovery_broker_alias = "OLD"
    absent = missing if missing is ... else 0
    flat = _recovered(account_id="NEW", net_qty=..., realized_pnl_scaled=absent, fees_scaled=absent)
    store._recovery_positions[f"NEW:S:{SYMBOL}"] = flat
    lot = _recovered(account_id="OLD", realized_pnl_scaled=5, fees_scaled=6)
    store._recovery_positions[f"OLD:S:{SYMBOL}"] = lot
    assert store.realized_before_fill(ALIAS_FILL) == 5
    store.on_fill(ALIAS_FILL)
    position = store.positions[f"NEW:S:{SYMBOL}"]
    assert (position.net_qty, position.realized_pnl_scaled, position.fees_scaled) == (1, 305, 6)


@pytest.mark.parametrize("missing", [..., None])
def test_an_aliased_lot_without_a_realized_amount_carries_none(store, missing) -> None:
    store._recovery_broker_alias = "OLD"
    store._recovery_positions[f"NEW:S:{SYMBOL}"] = _recovered(account_id="NEW", net_qty=0)
    store._recovery_positions[f"OLD:S:{SYMBOL}"] = _recovered(account_id="OLD", realized_pnl_scaled=missing)
    assert store.realized_before_fill(ALIAS_FILL) == 0


def test_an_open_lot_under_the_exact_account_is_not_joined_to_an_alias(store) -> None:
    store._recovery_broker_alias = "OLD"
    for account in ("NEW", "OLD"):
        store.load_recovery(account, SYMBOL, 2, 100, strategy_id="S")
    assert store._additional_alias_key_for(ALIAS_FILL, f"NEW:S:{SYMBOL}") is None


def test_a_malformed_recovered_entry_carries_nothing(store) -> None:
    store._recovery_positions[f"NEW:S:{SYMBOL}"] = "malformed"
    assert store.realized_before_fill(ALIAS_FILL) == 0


def test_an_alias_entry_without_a_quantity_is_not_an_open_lot(store) -> None:
    store._recovery_broker_alias = "OLD"
    store._recovery_positions[f"OLD:S:{SYMBOL}"] = _recovered(account_id="OLD", net_qty=...)
    assert store._alias_recovery_key_for(ALIAS_FILL) is None
    store._recovery_positions[f"OLD:{SYMBOL}"] = _recovered(account_id="OLD", strategy_id="")
    assert store._alias_recovery_key_for(ALIAS_FILL) == f"OLD:{SYMBOL}"


@pytest.mark.parametrize(("avg", "value"), [(0, 20), (1, 0), (-1, 0)])
def test_the_lowest_mid_values_every_lot_with_a_known_cost(store, avg, value) -> None:
    store.positions[f"A:S:{SYMBOL}"] = Position("A", "S", SYMBOL, net_qty=2, avg_price_scaled=avg)
    assert store.mark_to_market({SYMBOL: 1}) == value
    store.positions.clear()
    store.load_recovery("A", SYMBOL, 2, avg, strategy_id="S")
    assert store.mark_to_market({SYMBOL: 1}) == value


def test_a_recovered_lot_is_shown_with_its_amounts(store) -> None:
    store.load_recovery("A", SYMBOL, 2, 100, 7, 8, "S")
    shown = store.snapshot_open_positions()[f"recovery:A:S:{SYMBOL}"]
    assert (shown.avg_price_scaled, shown.realized_pnl_scaled, shown.fees_scaled) == (100, 7, 8)


@pytest.mark.parametrize("missing", [..., None, 0])
def test_a_recovered_lot_without_amounts_is_shown_with_zeros(store, missing) -> None:
    amounts = {"avg_price_scaled": missing, "realized_pnl_scaled": missing, "fees_scaled": missing}
    store._recovery_positions["r"] = _recovered(**amounts)
    shown = store.snapshot_open_positions()["recovery:r"]
    assert (shown.avg_price_scaled, shown.realized_pnl_scaled, shown.fees_scaled) == (0, 0, 0)


def test_a_reset_leaves_an_empty_book(store) -> None:
    store.on_fill(_fill(Side.BUY, 1))
    store.load_recovery("B", SYMBOL, 2, 100, 7, 8, "S")
    store._peak_equity_scaled = store._total_realized_pnl_scaled = store._evicted_realized_pnl_scaled = 9
    assert store.reset() == 1
    assert (store.positions, store._recovery_positions) == ({}, {})
    assert (store._peak_equity_scaled, store.total_pnl, store._evicted_realized_pnl_scaled) == (0, 0, 0)


@pytest.mark.parametrize(("held", "evicted"), [(3, 1), (20, 2), (30, 3)])
def test_the_oldest_tenth_of_flat_positions_is_evicted(store, held, evicted) -> None:
    for age in range(held, 0, -1):
        store.positions[str(age)] = Position("A", "S", str(age), last_update_ts=age)
    store._evict_flat_positions()
    assert set(store.positions) == {str(age) for age in range(evicted + 1, held + 1)}


def test_the_per_symbol_book_counts_live_and_recovered_lots(store) -> None:
    store.on_fill(_fill(Side.BUY, 2))
    store.on_fill(_fill(Side.BUY, 1, account="B"))
    store.on_fill(_fill(Side.SELL, 1, account="B"))
    store._recovery_positions = {
        "TXFR1": {"net_qty": 1},
        "A:S:TMFR1": {"symbol": "TMFR1", "net_qty": 3},
        "A:OLD:MXFR1": {"net_qty": -4},
        "A:S:NOQTY": {"symbol": "NOQTY"},
        "A:S:BROKEN": None,
    }
    totals = store.net_qty_by_symbol()
    assert totals == {"TMFR1": 5, "MXFR1": -4, "NOQTY": 0, "TXFR1": 1}
    assert all(store.net_qty_for_symbol(symbol) == qty for symbol, qty in totals.items())
