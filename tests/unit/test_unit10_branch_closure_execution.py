"""Unit 10 money-safety branches in execution/normalizer.py and execution/positions.py.

Integer action codes must map to a side only for the exact broker values, and a
recovery row that is not a plain dict must still be removable by reconciliation.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Any

import pytest

import hft_platform.execution.normalizer as normalizer_module
from hft_platform.contracts.execution import Side
from hft_platform.execution.normalizer import ExecutionNormalizer, RawExecEvent
from hft_platform.execution.positions import PositionStore

SYMBOL = "TMFK6"
REALIZED_SCALED = 700_000


def _deal(action: Any) -> RawExecEvent:
    return RawExecEvent(
        topic="deal",
        data={
            "price": 100.5,
            "quantity": 2,
            "action": action,
            "code": "2330",
            "seqno": "SEQ-1",
            "ordno": "ORD-1",
            "account_id": "test-acct",
        },
        ingest_ts_ns=1_000_000_000,
    )


@pytest.mark.parametrize(("action", "expected"), [(1, Side.BUY), (-1, Side.SELL)])
def test_normalize_fill_maps_integer_action_codes_to_the_same_fill_as_the_named_side(action, expected):
    named = "Buy" if expected == Side.BUY else "Sell"
    norm = ExecutionNormalizer(default_account_id="test-acct")

    coded = norm.normalize_fill(_deal(action))
    reference = norm.normalize_fill(_deal(named))

    assert coded is not None and reference is not None
    assert coded.side == expected
    assert (coded.side, coded.qty, coded.price, coded.symbol) == (
        reference.side,
        reference.qty,
        reference.price,
        reference.symbol,
    )


@pytest.mark.parametrize("action", [True, 0, 2, 1.0])
def test_normalize_fill_refuses_an_action_that_is_not_exactly_the_integer_buy_or_sell_code(action, module_log_sink):
    events = module_log_sink(normalizer_module)
    norm = ExecutionNormalizer(default_account_id="test-acct")

    fill = norm.normalize_fill(_deal(action))

    assert fill is None
    rejected = [e for e in events if e["event"] == "fill_rejected_unknown_side"]
    assert [e["action_type"] for e in rejected] == [type(action).__name__]


def test_clear_symbol_positions_banks_the_realized_pnl_of_a_dict_recovery_row():
    store = PositionStore()
    store._recovery_positions = {
        "A1:S1:TMFK6": {"symbol": SYMBOL, "strategy_id": "S1", "realized_pnl_scaled": REALIZED_SCALED},
    }

    removed = store.clear_symbol_positions(SYMBOL)

    assert removed == 0
    assert store._recovery_positions == {}
    assert store._evicted_realized_pnl_scaled == REALIZED_SCALED


def test_clear_symbol_positions_removes_a_non_dict_recovery_row_without_banking_its_pnl():
    store = PositionStore()
    foreign_row = MappingProxyType({"symbol": SYMBOL, "strategy_id": "S1", "realized_pnl_scaled": REALIZED_SCALED})
    store._recovery_positions = {"A1:S1:TMFK6": foreign_row}

    removed = store.clear_symbol_positions(SYMBOL)

    assert removed == 0
    assert store._recovery_positions == {}
    assert store._evicted_realized_pnl_scaled == 0


def test_clear_symbol_positions_keeps_a_recovery_row_of_another_strategy():
    store = PositionStore()
    store._recovery_positions = {
        "A1:S1:TMFK6": {"symbol": SYMBOL, "strategy_id": "S1", "realized_pnl_scaled": REALIZED_SCALED},
        "A1:S2:TMFK6": {"symbol": SYMBOL, "strategy_id": "S2", "realized_pnl_scaled": 5},
    }

    store.clear_symbol_positions(SYMBOL, strategy_id="S1")

    assert set(store._recovery_positions) == {"A1:S2:TMFK6"}
    assert store._evicted_realized_pnl_scaled == REALIZED_SCALED
