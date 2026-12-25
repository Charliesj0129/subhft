"""Fill limits are exact at the 64-bit edges, and a zero price scale reads as one."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import Side
from hft_platform.core.pricing import FixedPriceScaleProvider, PriceCodec, SymbolMetadataPriceScaleProvider
from hft_platform.execution.fill_validation import MAX_I64, validate_fill

FILL = FillEvent(
    fill_id="F1",
    account_id="A",
    order_id="O1",
    strategy_id="S",
    symbol="TMFR1",
    side=Side.BUY,
    qty=1,
    price=200_000_000,
    fee=0,
    tax=0,
    ingest_ts_ns=1,
    match_ts_ns=1,
)


@pytest.mark.parametrize(
    ("field", "limit", "beyond"),
    [
        ("qty", MAX_I64, MAX_I64 + 1),
        ("price", MAX_I64, MAX_I64 + 1),
        ("fee", MAX_I64, MAX_I64 + 1),
        ("tax", -MAX_I64 - 1, -MAX_I64 - 2),
    ],
)
def test_a_fill_value_is_accepted_at_the_int64_limit_and_refused_beyond(field, limit, beyond) -> None:
    validate_fill(replace(FILL, **{field: limit}))
    with pytest.raises(ValueError, match="invalid fill"):
        validate_fill(replace(FILL, **{field: beyond}))


def test_a_missing_price_scale_is_one() -> None:
    assert FixedPriceScaleProvider(scale=0).price_scale("X") == 1
    assert SymbolMetadataPriceScaleProvider(metadata={}).price_scale("X") == 1


def test_a_decimal_price_is_multiplied_by_the_scale() -> None:
    assert PriceCodec(FixedPriceScaleProvider(10_000)).scale("X", Decimal("21.5")) == 215_000
