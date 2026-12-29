"""Risk validators at their edges: a flat book, a one-lot book, and prices one unit from a bound."""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side
from hft_platform.core import timebase
from hft_platform.risk.validators import (
    PositionLimitValidator,
    PriceBandValidator,
    RiskValidator,
    _pending_quantities,
    _reduces_with_pending,
)

NOW_NS = 1_800_000_000_000_000_000
MAX_AGE_NS = 10 * 1_000_000_000


def _intent(side: Side = Side.BUY, qty: int = 1, price: int = 100) -> OrderIntent:
    return OrderIntent(1, "S", "AAA", IntentType.NEW, side, price, qty)


@pytest.mark.parametrize("pending", [[1, 2], (1, 2, 3)])
def test_a_pending_snapshot_must_be_a_pair(pending) -> None:
    with pytest.raises(ValueError, match="invalid pending snapshot"):
        _pending_quantities(lambda *_: pending, "AAA", "S")


@pytest.mark.parametrize("side", [Side.BUY, Side.SELL])
def test_nothing_reduces_a_flat_book_whatever_is_pending(side) -> None:
    def unavailable(*_):
        raise RuntimeError("no snapshot")

    assert _reduces_with_pending(0, _intent(side), unavailable) is False


def test_an_unusable_scale_counts_as_one() -> None:
    validator = RiskValidator({})
    validator.price_codec = SimpleNamespace(scale_factor=lambda _symbol: 0)
    assert validator._scale_factor("AAA") == 1


def test_a_numpy_point_value_of_one_is_kept() -> None:
    validator = RiskValidator({})
    validator._multiplier_fn = lambda _symbol: np.int64(1)
    assert validator._contract_multiplier("AAA") == 1


@pytest.mark.parametrize("flat", [{}, {"net_qty": None}, {"net_qty": 0}])
def test_a_position_without_a_quantity_is_flat(flat) -> None:
    book = {"a": SimpleNamespace(symbol="AAA", **flat), "b": SimpleNamespace(symbol="AAA", net_qty=3)}
    validator = RiskValidator({}, position_provider=SimpleNamespace(positions=book))
    assert validator._current_position("AAA", "S") == 3


class _Lob:
    def __init__(self, l1, snapshot_mid=None) -> None:
        self.l1 = l1
        self.snapshot_mid = snapshot_mid

    def get_l1_scaled(self, _symbol):
        return self.l1

    def get_book_snapshot(self, _symbol):
        return {"mid_price": self.snapshot_mid}


class _BookLob(_Lob):
    def __init__(self, exch_ts: int) -> None:
        super().__init__((0, 0, 0, 200))
        self.exch_ts = exch_ts

    def get_book(self, _symbol):
        return SimpleNamespace(exch_ts=self.exch_ts)


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    monkeypatch.setattr(timebase, "now_ns", lambda: NOW_NS)


def _band(lob=None, **defaults) -> PriceBandValidator:
    return PriceBandValidator({"global_defaults": {"tick_size": 1, **defaults}}, lob=lob)


def _mid(lob) -> int | None:
    return _band(lob)._get_mid_price("AAA")


def test_the_lowest_positive_price_is_a_price() -> None:
    assert _band().check(_intent(price=1)) == (True, "OK")


def test_an_order_without_a_quantity_is_refused() -> None:
    order = SimpleNamespace(intent_type=IntentType.NEW, price=100, symbol="AAA", strategy_id="S")
    assert _band().check(order) == (False, "QTY_ZERO_OR_NEG")


def test_the_default_band_is_twenty_ticks_and_applies_to_the_lowest_mid() -> None:
    validator = _band(_Lob((NOW_NS, 0, 0, 2)))
    validator._shared_scale_cache["AAA"] = 1
    assert validator.check(_intent(price=21)) == (True, "OK")
    assert validator.check(_intent(price=22))[1].startswith("PRICE_OUTSIDE_BAND")


@pytest.mark.parametrize(
    ("exch_ts", "mid"), [(NOW_NS - MAX_AGE_NS, 100), (NOW_NS - MAX_AGE_NS - 1, None), (1, None), (0, 100)]
)
@pytest.mark.parametrize("lob", [_BookLob, lambda ts: _Lob((ts, 0, 0, 200))])
def test_a_mid_is_usable_up_to_the_maximum_age(lob, exch_ts, mid) -> None:
    assert _mid(lob(exch_ts)) == mid


@pytest.mark.parametrize(("mid_x2", "mid"), [(0, 77), (None, 77), (1, 0), (2, 1)])
def test_the_snapshot_is_read_only_when_the_top_of_book_has_no_mid(mid_x2, mid) -> None:
    assert _mid(_Lob((NOW_NS, 0, 0, mid_x2), snapshot_mid=77)) == mid


def _limit(net: int, max_lots: int) -> PositionLimitValidator:
    config = {"global_defaults": {"max_position_lots": max_lots}}
    return PositionLimitValidator(config, position_provider=lambda *_: net)


@pytest.mark.parametrize(
    ("net", "side", "qty", "max_lots", "allowed"),
    [
        (5, Side.SELL, 0, 1, False),
        (-5, Side.BUY, 0, 1, False),
        (5, Side.SELL, 6, 0, False),
        (-5, Side.BUY, 6, 0, False),
        (1, Side.SELL, 1, -1, True),
        (-1, Side.BUY, 1, -1, True),
    ],
)
def test_over_the_limit_only_a_strict_reduction_passes(net, side, qty, max_lots, allowed) -> None:
    ok, reason = _limit(net, max_lots).check(_intent(side, qty))
    assert ok is allowed
    assert reason.startswith("REDUCE_ONLY_BYPASS" if allowed else "POSITION_LIMIT_EXCEEDED")
