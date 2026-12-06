"""Malformed orders must never consume another order's reservation."""

from types import SimpleNamespace

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side, StormGuardState
from hft_platform.gateway.channel import IntentEnvelope, LocalIntentChannel
from hft_platform.gateway.dedup import IdempotencyStore
from hft_platform.gateway.exposure import ExposureKey, ExposureStore
from hft_platform.gateway.policy import GatewayPolicy
from hft_platform.gateway.service import GatewayService


class RejectingRisk:
    def evaluate(self, intent):
        return SimpleNamespace(approved=False, reason_code="INVALID", intent=intent)


@pytest.mark.parametrize("intent_type", [IntentType.NEW, IntentType.AMEND])
@pytest.mark.parametrize("price,qty", [(-1_000_000, 1), (1_000_000, -1), (-1_000_000, -1)])
def test_invalid_notional_is_rejected_before_exposure_mutation(intent_type, price, qty) -> None:
    store = ExposureStore()
    key = ExposureKey("default", "s", "TX")
    assert store.check_and_update_typed(
        key, intent_type=int(intent_type), price=price, qty=qty, order_key="invalid"
    ) == (
        False,
        "EXPOSURE_INVALID_PRICE_OR_QTY",
    )
    assert store.global_notional == 0


@pytest.mark.parametrize("intent_type", [IntentType.CANCEL, IntentType.FORCE_FLAT])
def test_safety_exit_with_negative_values_bypasses_exposure_check(intent_type) -> None:
    store = ExposureStore()
    assert store.check_and_update_typed(
        ExposureKey("default", "s", "TX"), intent_type=int(intent_type), price=-1, qty=-1
    ) == (True, "OK")
    assert store.global_notional == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("price,qty", [(-1_000_000, 1), (1_000_000, -1), (-1_000_000, -1)])
async def test_invalid_new_order_preserves_unknown_order_exposure(price: int, qty: int) -> None:
    store = ExposureStore(global_max_notional=1_000_000)
    key = ExposureKey("default", "s", "TX")
    assert store.check_and_update_typed(
        key, intent_type=int(IntentType.NEW), price=1_000_000, qty=1, order_key="unknown"
    ) == (True, "OK")
    policy = GatewayPolicy()
    policy._startup_holdoff_until = 0
    service = GatewayService(
        channel=LocalIntentChannel(maxsize=2),
        risk_engine=RejectingRisk(),
        order_adapter=SimpleNamespace(),
        exposure_store=store,
        dedup_store=IdempotencyStore(persist_enabled=False),
        storm_guard=SimpleNamespace(state=StormGuardState.NORMAL),
        policy=policy,
    )
    service._metrics_enabled = False
    intent = OrderIntent(
        intent_id=2,
        strategy_id="s",
        symbol="TX",
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=price,
        qty=qty,
        tif=TIF.LIMIT,
        idempotency_key="invalid",
    )
    await service._process_envelope(IntentEnvelope(intent=intent, enqueued_ns=0, ack_token="invalid"))
    assert store.global_notional == 1_000_000
    assert store.check_and_update_typed(
        key, intent_type=int(IntentType.NEW), price=1_000_000, qty=1, order_key="next"
    ) == (False, "GLOBAL_EXPOSURE_LIMIT")
