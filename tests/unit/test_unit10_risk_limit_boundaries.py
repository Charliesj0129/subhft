"""Exact risk-limit boundaries preserve the intended permit/reject decisions."""

import pytest

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side
from hft_platform.core import timebase
from hft_platform.risk.validators import (
    DailyLossLimitValidator,
    ExpiringContractValidator,
    MaxNotionalValidator,
    PerSymbolNotionalValidator,
    PositionLimitValidator,
    PriceBandValidator,
)


def _intent(price: int = 100_000, qty: int = 1) -> OrderIntent:
    return OrderIntent(
        intent_id=1,
        strategy_id="test",
        symbol="AAA",
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=price,
        qty=qty,
    )


@pytest.mark.parametrize("validator_type", [MaxNotionalValidator, PerSymbolNotionalValidator])
@pytest.mark.parametrize(("price", "allowed"), [(99_999, True), (100_000, True), (100_001, False)])
def test_notional_limit_allows_exact_cap_and_rejects_above(validator_type, price: int, allowed: bool) -> None:
    validator = validator_type({"global_defaults": {"max_notional": 10, "per_symbol_max_notional": 10}})
    ok, reason = validator.check(_intent(price=price))
    assert ok is allowed, reason
    assert reason == "OK" if allowed else "NOTIONAL_EXCEEDED" in reason


@pytest.mark.parametrize(("qty", "allowed"), [(1, True), (2, True), (3, False)])
def test_position_limit_allows_exact_cap_and_rejects_above(qty: int, allowed: bool) -> None:
    validator = PositionLimitValidator({"global_defaults": {"max_position_lots": 2}})
    ok, reason = validator.check(_intent(qty=qty))
    assert ok is allowed, reason
    assert reason == "OK" if allowed else "POSITION_LIMIT_EXCEEDED" in reason


@pytest.mark.parametrize(("loss", "allowed"), [(9_999, True), (10_000, False), (10_001, False)])
def test_daily_soft_loss_rejects_at_threshold(monkeypatch, loss: int, allowed: bool) -> None:
    monkeypatch.setattr(timebase, "now_ns", lambda: 1_800_000_000_000_000_000)
    validator = DailyLossLimitValidator(
        {"intraday_pnl": {"soft_limit_ntd": 1, "hard_limit_ntd": 10, "price_scale": 10_000}}
    )
    validator.record_pnl("test", -loss)
    ok, reason = validator.check(_intent())
    assert ok is allowed, reason
    assert validator.soft_limit_active is not allowed
    assert reason == "OK" if allowed else "SOFT_LIMIT" in reason


@pytest.mark.parametrize(("offset", "allowed"), [(-1, False), (0, True), (1, True)])
def test_expiry_window_end_is_exclusive(monkeypatch, offset: int, allowed: bool) -> None:
    end = 1_800_000_000_000_000_000
    monkeypatch.setattr(timebase, "now_ns", lambda: end + offset)
    validator = ExpiringContractValidator({})
    validator._window_ns_cache["AAA"] = (end - 100, end)
    ok, reason = validator.check(_intent())
    assert ok is allowed, reason
    assert reason == "OK" if allowed else "EXPIRY_CUTOFF" in reason


def test_breakeven_pnl_is_allowed_even_with_zero_loss_limit(monkeypatch) -> None:
    monkeypatch.setattr(timebase, "now_ns", lambda: 1_800_000_000_000_000_000)
    validator = DailyLossLimitValidator({"global_defaults": {"max_daily_loss": 0}})
    assert validator.check(_intent()) == (True, "OK")
    assert validator.halt_triggered is False


def test_price_band_ignores_mid_that_rounds_to_zero() -> None:
    class TinyMidBook:
        def get_l1_scaled(self, symbol: str) -> tuple[int, int, int, int]:
            return (0, 0, 0, 1)

    validator = PriceBandValidator(
        {"global_defaults": {"max_price_cap": 100, "tick_size": 0.01, "price_band_ticks": 1}},
        lob=TinyMidBook(),
    )
    assert validator.check(_intent()) == (True, "OK")
