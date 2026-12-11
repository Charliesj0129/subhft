"""Bounded fill-position kernel parity against the production Position implementation."""

import random

import numpy as np
import pytest

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import Side
from hft_platform.execution.positions import Position
from hft_platform.hotpath.unit04_position import update_position


def _fill(side, quantity, price, fee, ts):
    return FillEvent(
        fill_id="synthetic",
        account_id="synthetic",
        order_id="synthetic",
        strategy_id="synthetic",
        symbol="TEST",
        side=Side(side),
        qty=quantity,
        price=price,
        fee=fee,
        tax=0,
        ingest_ts_ns=ts,
        match_ts_ns=ts,
    )


def test_position_kernel_matches_python_for_open_close_flip_and_weighted_average():
    rng = random.Random(104)
    state = np.zeros(5, dtype=np.int64)
    position = Position("synthetic", "synthetic", "TEST")
    for ts in range(1, 10_001):
        side = rng.randrange(2)
        quantity = rng.randrange(1, 6)
        price = rng.randrange(900_000, 1_100_000)
        fee = rng.randrange(0, 100)
        multiplier = rng.choice((1, 10, 50, 200))
        fill = _fill(side, quantity, price, fee, ts)
        position.update(fill, contract_multiplier=multiplier)
        assert update_position(state, side, quantity, price, fee, ts, multiplier)
        assert tuple(state) == (
            position.net_qty,
            position.avg_price_scaled,
            position.realized_pnl_scaled,
            position.fees_scaled,
            position.last_update_ts,
        )


@pytest.mark.parametrize(
    ("side", "quantity", "price", "fee", "ts", "multiplier"),
    [
        (2, 1, 1, 0, 1, 1),
        (0, 0, 1, 0, 1, 1),
        (0, 1_000_001, 1, 0, 1, 1),
        (0, 1, 1_000_000_001, 0, 1, 1),
        (0, 1, 1, -1, 1, 1),
        (0, 1, 1, 0, -1, 1),
        (0, 1, 1, 0, 1, 201),
    ],
)
def test_position_kernel_rejects_out_of_domain_without_mutating(side, quantity, price, fee, ts, multiplier):
    state = np.array([1, 100, 10, 5, 1], dtype=np.int64)
    before = state.copy()
    assert not update_position(state, side, quantity, price, fee, ts, multiplier)
    assert np.array_equal(state, before)


def test_position_kernel_rejects_net_overflow_without_mutating():
    state = np.array([1_000_000, 1_000_000, 0, 0, 1], dtype=np.int64)
    before = state.copy()
    assert not update_position(state, 0, 1, 1_000_000, 0, 2, 200)
    assert np.array_equal(state, before)


def test_position_kernel_preserves_large_scaled_pnl_within_domain():
    state = np.array([1_000_000, 0, 0, 0, 1], dtype=np.int64)
    assert update_position(state, 1, 1_000_000, 1_000_000_000, 0, 2, 200)
    assert tuple(state) == (0, 0, 200_000_000_000_000_000, 0, 2)
    before = state.copy()
    assert not update_position(state, 0, 1, 1, 0, 3, 200)
    assert np.array_equal(state, before)
