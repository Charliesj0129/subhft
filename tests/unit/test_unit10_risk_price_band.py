"""Price-band boundaries stay enforced on both fresh and cached checks."""

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.risk.validators import PriceBandValidator


def _intent(price: int) -> OrderIntent:
    return OrderIntent(
        intent_id=1,
        strategy_id="s1",
        symbol="AAA",
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=price,
        qty=1,
        tif=TIF.LIMIT,
        target_order_id=None,
        timestamp_ns=0,
    )


class _Book:
    def __init__(self, mid_x2: int | None) -> None:
        self.mid_x2 = mid_x2

    def get_l1_scaled(self, symbol: str) -> tuple[int, int, int, int] | None:
        return None if self.mid_x2 is None else (0, 0, 0, self.mid_x2)

    def get_book_snapshot(self, symbol: str) -> None:
        return None


@pytest.mark.parametrize(
    ("price", "allowed"),
    [(8_999, False), (9_000, True), (11_000, True), (11_001, False)],
)
def test_price_band_enforces_scaled_boundaries_on_fresh_and_cached_checks(price: int, allowed: bool) -> None:
    config = {"global_defaults": {"max_price_cap": 5, "tick_size": 0.01, "price_band_ticks": 10}}
    validator = PriceBandValidator(config, lob=_Book(20_000))
    intent = _intent(price)
    for _ in range(2):
        ok, reason = validator.check(intent)
        assert ok is allowed
        assert reason == "OK" if allowed else reason.startswith("PRICE_OUTSIDE_BAND")


@pytest.mark.parametrize("mid_x2", [None, 0])
def test_price_band_accepts_cap_checked_order_when_mid_is_unavailable(mid_x2: int | None) -> None:
    config = {"global_defaults": {"max_price_cap": 5, "tick_size": 0.01, "price_band_ticks": 10}}
    validator = PriceBandValidator(config, lob=_Book(mid_x2))
    assert validator.check(_intent(20_000)) == (True, "OK")
