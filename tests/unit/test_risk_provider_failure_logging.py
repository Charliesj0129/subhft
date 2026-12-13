"""Position lookup failures stay fail-closed without per-order warning work."""

from unittest.mock import Mock

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side
from hft_platform.risk.validators import PositionLimitValidator


def test_position_failure_rejects_every_order_and_logs_once_until_recovery(monkeypatch):
    provider = Mock(
        side_effect=[RuntimeError("unavailable"), RuntimeError("unavailable"), 0, RuntimeError("unavailable")]
    )
    warning = Mock()
    monkeypatch.setattr("hft_platform.risk.validators.logger.warning", warning)
    validator = PositionLimitValidator({}, position_provider=provider)
    intent = OrderIntent(
        intent_id=1,
        strategy_id="s1",
        symbol="2330",
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=1_000_000,
        qty=1,
    )

    assert validator.check(intent) == (False, "POSITION_UNAVAILABLE")
    assert validator.check(intent) == (False, "POSITION_UNAVAILABLE")
    warning.assert_called_once_with("position_limit_provider_failed", error_type="RuntimeError")
    assert validator.check(intent) == (True, "OK")
    assert validator.check(intent) == (False, "POSITION_UNAVAILABLE")
    assert warning.call_count == 2
    assert provider.call_count == 4
