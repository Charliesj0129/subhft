"""Unconfirmed orders must retain exposure regardless of their age."""

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.gateway.exposure import ExposureKey, ExposureStore
from hft_platform.hotpath import risk as hot_risk
from hft_platform.risk.validators import PositionLimitValidator


@pytest.mark.xfail(
    strict=True,
    reason="Exposure is released by age, as on main, until the per-order pending ledger (owner decision 1B) lands.",
)
def test_unconfirmed_order_exposure_survives_expiry():
    store = ExposureStore(global_max_notional=1_000_000)
    key = ExposureKey(account="a", strategy_id="s", symbol="TXF")
    ok, _ = store.check_and_update_typed(
        key, intent_type=int(IntentType.NEW), price=1_000_000, qty=1, order_key="order-1"
    )
    assert ok
    store._order_ts["order-1"] = 0
    assert store.expire_stale_orders(30) == 0
    assert store.global_notional == 1_000_000
    ok, reason = store.check_and_update_typed(
        key, intent_type=int(IntentType.NEW), price=1_000_000, qty=1, order_key="order-2"
    )
    assert not ok
    assert reason == "GLOBAL_EXPOSURE_LIMIT"


def test_unconfirmed_downward_amend_preserves_original_reservation():
    store = ExposureStore(global_max_notional=1_000_000)
    key = ExposureKey(account="a", strategy_id="s", symbol="TXF")
    ok, _ = store.check_and_update_typed(
        key, intent_type=int(IntentType.NEW), price=1_000_000, qty=1, order_key="order-1"
    )
    assert ok
    ok, _ = store.check_and_update_typed(
        key, intent_type=int(IntentType.AMEND), price=500_000, qty=1, target_order_key="order-1"
    )
    assert ok
    assert store.global_notional == 1_000_000


@pytest.mark.parametrize("mode", ["raises", "none"])
def test_position_limit_rejects_provider_failure(mode):
    def unavailable(symbol, strategy_id):
        if mode == "raises":
            raise RuntimeError("position unavailable")
        return None

    validator = PositionLimitValidator({"global_defaults": {"max_position_lots": 1}}, position_provider=unavailable)
    intent = OrderIntent(
        intent_id=1,
        strategy_id="s",
        symbol="TXF",
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=1_000_000,
        qty=1,
        tif=TIF.LIMIT,
    )
    ok, reason = validator.check(intent)
    assert not ok
    assert reason == "POSITION_UNAVAILABLE"


def test_notional_overflow_routes_to_slow_path():
    ctl, rk = hot_risk.new_control(1)
    ctl[hot_risk.K_TRADING_ENABLED] = 1
    ctl[hot_risk.K_PUBLISH_MAX_AGE] = 1
    ctl[hot_risk.K_DL_OPEN_OK] = 1
    ctl[hot_risk.K_DL_VALID_UNTIL] = 1
    ctl[hot_risk.K_MAX_LOTS] = 1
    rk[0, hot_risk.RK_VALID] = 1
    rk[0, hot_risk.RK_PRICE_CAP] = hot_risk.INT64_MAX
    rk[0, hot_risk.RK_MAX_NOTIONAL] = hot_risk.INT64_MAX
    rk[0, hot_risk.RK_PER_SYM_NOTIONAL] = hot_risk.INT64_MAX
    rk[0, hot_risk.RK_MULT] = 4
    code, _, _ = hot_risk.risk_check_new(ctl, rk, 0, 0, 5_000_000_000_000_000_000, 1, 0, 0)
    assert code == hot_risk.S_OVERFLOW


@pytest.mark.parametrize("published,now,max_age", [(10, 9, 10), (10, 10, -1), (-2, -1, 10), (-1, 1, 10)])
def test_kernel_invalid_publication_clock_routes_to_slow_path(published, now, max_age):
    ctl, rk = hot_risk.new_control(1)
    ctl[hot_risk.K_TRADING_ENABLED] = 1
    ctl[hot_risk.K_PUBLISH_MONO] = published
    ctl[hot_risk.K_PUBLISH_MAX_AGE] = max_age
    ctl[hot_risk.K_DL_OPEN_OK] = 1
    ctl[hot_risk.K_DL_VALID_UNTIL] = 1
    ctl[hot_risk.K_MAX_LOTS] = 1
    rk[0, hot_risk.RK_VALID] = 1
    rk[0, hot_risk.RK_PRICE_CAP] = 100_000
    rk[0, hot_risk.RK_MAX_NOTIONAL] = 100_000
    rk[0, hot_risk.RK_PER_SYM_NOTIONAL] = 100_000
    rk[0, hot_risk.RK_MULT] = 1
    code, _, _ = hot_risk.risk_check_new(ctl, rk, 0, 0, 10_000, 1, 0, now)
    assert code == hot_risk.S_STALE_CONTROL


@pytest.mark.parametrize("net,side", [(2**63 - 1, 0), (-(2**63), 1), (-(2**63) + 1, 1)])
def test_position_overflow_routes_to_slow_path(net, side):
    ctl, rk = hot_risk.new_control(1)
    ctl[hot_risk.K_TRADING_ENABLED] = 1
    ctl[hot_risk.K_PUBLISH_MAX_AGE] = 1
    ctl[hot_risk.K_DL_OPEN_OK] = 1
    ctl[hot_risk.K_DL_VALID_UNTIL] = 1
    ctl[hot_risk.K_MAX_LOTS] = 10
    rk[0, hot_risk.RK_VALID] = 1
    rk[0, hot_risk.RK_PRICE_CAP] = 100_000
    rk[0, hot_risk.RK_MAX_NOTIONAL] = 100_000
    rk[0, hot_risk.RK_PER_SYM_NOTIONAL] = 100_000
    rk[0, hot_risk.RK_MULT] = 1
    rk[0, hot_risk.RK_NET] = net
    code, _, _ = hot_risk.risk_check_new(ctl, rk, 0, side, 10_000, 1, 0, 0)
    assert code == hot_risk.S_OVERFLOW


@pytest.mark.parametrize("net", [-(2**63), -(2**63) + 1, -10, -1, 0, 1, 10, 2**63 - 1])
@pytest.mark.parametrize("side", [0, 1])
@pytest.mark.parametrize("qty", [1, 10, 20, 2**63 - 1])
def test_reducing_position_matches_python_integer_oracle(net, side, qty):
    resulting = net + (qty if side == 0 else -qty)
    assert hot_risk.reduces(side, qty, net) == (abs(resulting) < abs(net))


def test_minimum_position_cover_with_limit_breach_uses_slow_path():
    ctl, rk = hot_risk.new_control(1)
    ctl[hot_risk.K_TRADING_ENABLED] = 1
    ctl[hot_risk.K_PUBLISH_MAX_AGE] = 1
    rk[0, hot_risk.RK_VALID] = 1
    rk[0, hot_risk.RK_PRICE_CAP] = 9_999
    rk[0, hot_risk.RK_NET] = -(2**63)
    code, _, _ = hot_risk.risk_check_new(ctl, rk, 0, 0, 10_000, 1, 0, 0)
    assert code == hot_risk.S_REDUCE_BYPASS


@pytest.mark.parametrize("side", [-1, 2])
def test_kernel_rejects_invalid_order_side(side):
    ctl, rk = hot_risk.new_control(1)
    ctl[hot_risk.K_TRADING_ENABLED] = 1
    ctl[hot_risk.K_PUBLISH_MAX_AGE] = 1
    ctl[hot_risk.K_DL_OPEN_OK] = 1
    ctl[hot_risk.K_DL_VALID_UNTIL] = 1
    ctl[hot_risk.K_MAX_LOTS] = 10
    rk[0, hot_risk.RK_VALID] = 1
    rk[0, hot_risk.RK_PRICE_CAP] = 100_000
    rk[0, hot_risk.RK_MAX_NOTIONAL] = 100_000
    rk[0, hot_risk.RK_PER_SYM_NOTIONAL] = 100_000
    rk[0, hot_risk.RK_MULT] = 1
    code, _, _ = hot_risk.risk_check_new(ctl, rk, 0, side, 10_000, 1, 0, 0)
    assert code == hot_risk.R_INVALID_SIDE
