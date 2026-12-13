"""validators.py: reduce-only qty guard, position-provider shapes, reload, mid-price fallback."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side
from hft_platform.core.pricing import FixedPriceScaleProvider
from hft_platform.risk.validators import PriceBandValidator, RiskValidator, _reduces_with_pending

SCALE = 10_000


def _intent(*, side=Side.SELL, qty=1, price=1_000_000, symbol="TMFK6", strategy_id="s1") -> SimpleNamespace:
    return SimpleNamespace(side=side, qty=qty, price=price, symbol=symbol, strategy_id=strategy_id)


def _order_intent(*, price: int, qty: int = 1, symbol: str = "TMFK6") -> OrderIntent:
    return OrderIntent(
        intent_id=1,
        strategy_id="s1",
        symbol=symbol,
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=price,
        qty=qty,
    )


def _config() -> dict:
    return {
        "global_defaults": {"max_price_cap": 5000.0, "price_band_ticks": 20, "tick_size": 0.01},
        "strategies": {},
    }


@pytest.mark.parametrize("qty", [0, -1, -100])
def test_reduces_with_pending_rejects_a_nonpositive_qty_even_against_a_held_position(qty):
    assert _reduces_with_pending(5, _intent(side=Side.SELL, qty=qty), None) is False
    assert _reduces_with_pending(-5, _intent(side=Side.BUY, qty=qty), None) is False


def test_reduces_with_pending_accepts_a_positive_qty_that_shrinks_the_position():
    assert _reduces_with_pending(5, _intent(side=Side.SELL, qty=5), None) is True
    assert _reduces_with_pending(5, _intent(side=Side.SELL, qty=6), None) is False
    assert _reduces_with_pending(-5, _intent(side=Side.BUY, qty=5), None) is True


def test_reduces_with_pending_counts_outstanding_orders_against_the_position():
    def pending(symbol, strategy_id):
        return 0, 3

    assert _reduces_with_pending(5, _intent(side=Side.SELL, qty=2), pending) is True
    assert _reduces_with_pending(5, _intent(side=Side.SELL, qty=3), pending) is False


def test_current_position_asks_a_net_qty_for_symbol_provider_for_the_strategy():
    calls: list[tuple[str, str]] = []

    class Provider:
        def net_qty_for_symbol(self, symbol, strategy_id):
            calls.append((symbol, strategy_id))
            return -7

    validator = RiskValidator(_config(), FixedPriceScaleProvider(), position_provider=Provider())

    assert validator._current_position("TMFK6", "s1") == -7
    assert calls == [("TMFK6", "s1")]


def test_current_position_sums_positions_dict_when_provider_has_no_net_qty_method():
    positions = {
        "a": SimpleNamespace(symbol="TMFK6", strategy_id="s1", net_qty=3),
        "b": SimpleNamespace(symbol="TMFK6", strategy_id="s1", net_qty=-1),
        "c": SimpleNamespace(symbol="TMFK6", strategy_id="other", net_qty=50),
        "d": SimpleNamespace(symbol="MXFK6", strategy_id="s1", net_qty=90),
    }
    validator = RiskValidator(
        _config(), FixedPriceScaleProvider(), position_provider=SimpleNamespace(positions=positions)
    )

    assert validator._current_position("TMFK6", "s1") == 2


def test_reduces_position_uses_net_qty_provider_object_to_clear_a_cover():
    provider = SimpleNamespace(net_qty_for_symbol=lambda symbol, strategy_id: 4)
    validator = RiskValidator(_config(), FixedPriceScaleProvider(), position_provider=provider)

    assert validator.reduces_position(_order_intent(price=1_000_000, qty=1)) is False
    sell = OrderIntent(
        intent_id=2, strategy_id="s1", symbol="TMFK6", intent_type=IntentType.NEW, side=Side.SELL, price=1, qty=4
    )
    assert validator.reduces_position(sell) is True


def test_reload_clears_dict_caches_and_leaves_non_dict_cache_attributes_alone():
    validator = PriceBandValidator(_config(), FixedPriceScaleProvider())
    validator._max_price_scaled_cache["TMFK6"] = 123
    validator._opaque_cache = ["kept"]
    validator._cache_handle = None

    validator.reload({"global_defaults": {"max_price_cap": 9000.0}, "strategies": {}})

    assert validator._max_price_scaled_cache == {}
    assert validator._opaque_cache == ["kept"]
    assert validator._cache_handle is None
    assert validator._max_price_cap_raw == 9000.0


def test_reload_makes_the_new_cap_bind_the_next_check():
    validator = PriceBandValidator(_config(), FixedPriceScaleProvider())
    too_high = _order_intent(price=6_000 * SCALE)
    assert validator.check(too_high)[0] is False

    validator.reload({"global_defaults": {"max_price_cap": 9000.0}, "strategies": {}})

    assert validator.check(too_high) == (True, "OK")


def test_mid_price_falls_back_to_book_snapshot_when_lob_has_no_l1_accessor():
    lob = SimpleNamespace(get_book_snapshot=lambda symbol: {"mid_price": 1_000_150.0})
    validator = PriceBandValidator(_config(), FixedPriceScaleProvider(), lob=lob)

    assert validator._get_mid_price("TMFK6") == 1_000_150


def test_mid_price_falls_back_to_book_snapshot_when_l1_accessor_is_not_callable():
    lob = SimpleNamespace(get_l1_scaled=None, get_book_snapshot=lambda symbol: {"mid_price": 2_000_000.0})
    validator = PriceBandValidator(_config(), FixedPriceScaleProvider(), lob=lob)

    assert validator._get_mid_price("TMFK6") == 2_000_000


@pytest.mark.parametrize("snapshot", [None, {}, {"mid_price": 0}, {"mid_price": None}])
def test_mid_price_is_unknown_when_snapshot_has_no_usable_mid(snapshot):
    lob = SimpleNamespace(get_book_snapshot=lambda symbol: snapshot)
    validator = PriceBandValidator(_config(), FixedPriceScaleProvider(), lob=lob)

    assert validator._get_mid_price("TMFK6") is None


def test_price_band_uses_the_snapshot_mid_when_lob_has_no_l1_accessor():
    lob = SimpleNamespace(get_book_snapshot=lambda symbol: {"mid_price": 1_000_000.0})
    validator = PriceBandValidator(_config(), FixedPriceScaleProvider(), lob=lob)
    band = 20 * int(0.01 * SCALE)

    inside = validator.check(_order_intent(price=1_000_000 + band))
    outside = validator.check(_order_intent(price=1_000_000 + band + 1))

    assert inside == (True, "OK")
    assert outside[0] is False
    assert outside[1].startswith("PRICE_OUTSIDE_BAND")
