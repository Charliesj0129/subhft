"""The stale-PnL grace boundary controls when the loss gate becomes fail-closed."""

import pytest

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side
from hft_platform.core import timebase
from hft_platform.risk.validators import DailyLossLimitValidator


@pytest.mark.parametrize(("extra_ns", "allowed"), [(0, True), (1, False)])
def test_stale_pnl_grace_boundary_switches_to_raw_loss(monkeypatch, extra_ns: int, allowed: bool) -> None:
    clock = [1_800_000_000_000_000_000]
    monkeypatch.setattr(timebase, "now_ns", lambda: clock[0])
    validator = DailyLossLimitValidator(
        {
            "global_defaults": {"max_daily_loss": 1_000_000},
            "intraday_pnl": {"soft_limit_ntd": 5000, "hard_limit_ntd": 1000, "price_scale": 10000},
        }
    )
    validator.update_unrealized(-800 * 10_000)
    validator.record_pnl("TEST", -800 * 10_000)
    clock[0] += validator._STALE_GRACE_NS + extra_ns
    intent = OrderIntent(
        intent_id=1,
        strategy_id="TEST",
        symbol="TMFD6",
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=200000000,
        qty=1,
    )

    approved, reason = validator.check(intent)

    assert approved is allowed, reason
    assert validator.halt_triggered is not allowed
    if not allowed:
        assert "DAILY_LOSS_LIMIT_EXCEEDED" in reason
