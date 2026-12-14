"""Repeated rejection must not consume another order's reservation."""

from unittest.mock import MagicMock

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.gateway.channel import TypedIntentEnvelope
from hft_platform.gateway.exposure import ExposureKey, ExposureStore
from tests.unit.test_gateway_service import _make_service


@pytest.mark.parametrize("typed", [False, True])
def test_exposure_release_preserves_other_order_on_duplicate(typed: bool) -> None:
    store = ExposureStore(global_max_notional=2_000_000)
    key = ExposureKey("default", "s1", "TX")
    intent = OrderIntent(
        intent_id=1,
        strategy_id="s1",
        symbol="TX",
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=1_000_000,
        qty=1,
        tif=TIF.LIMIT,
        idempotency_key="first",
    )
    assert store.check_and_update(key, intent, order_key="first")[0]
    assert store.check_and_update(key, intent, order_key="second")[0]
    for _ in range(2):
        if typed:
            store.release_exposure_typed(
                key, intent_type=int(IntentType.NEW), price=intent.price, qty=1, order_key="first"
            )
        else:
            store.release_exposure(key, intent, order_key="first")
    assert store.global_notional == 1_000_000
    assert store.check_and_update(key, intent, order_key="third")[0]
    assert not store.check_and_update(key, intent, order_key="fourth")[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["risk_exception", "not_leader"])
async def test_typed_reservation_released_by_identity_on_pre_dispatch_failure(failure: str) -> None:
    store = ExposureStore(global_max_notional=2_000_000)
    key = ExposureKey("default", "s1", "TX")
    intent = OrderIntent(
        intent_id=1,
        strategy_id="s1",
        symbol="TX",
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=1_000_000,
        qty=1,
        tif=TIF.LIMIT,
        idempotency_key="first",
    )
    assert store.check_and_update(key, intent, order_key="second")[0]
    svc, _ = _make_service(exposure_store=store)
    svc._risk_engine.typed_frame_view.return_value = intent
    if failure == "risk_exception":
        svc._risk_engine.evaluate_typed_frame.side_effect = RuntimeError("risk failure")
    else:
        svc._leader_lease = MagicMock()
        svc._leader_is_active = False
        svc._risk_engine.evaluate_typed_frame.return_value.approved = True
    frame = (
        "typed_intent_v1",
        intent.intent_id,
        intent.strategy_id,
        intent.symbol,
        int(intent.intent_type),
        int(intent.side),
        intent.price,
        intent.qty,
        int(intent.tif),
        "",
        intent.timestamp_ns,
        intent.source_ts_ns,
        intent.reason,
        intent.trace_id,
        intent.idempotency_key,
        intent.ttl_ns,
    )
    envelope = TypedIntentEnvelope(payload=frame, enqueued_ns=0, ack_token="first")
    if failure == "risk_exception":
        with pytest.raises(RuntimeError, match="risk failure"):
            await svc._process_envelope(envelope)
    else:
        await svc._process_envelope(envelope)
    assert store.global_notional == 1_000_000
    assert store.release_by_order("first") == 0
    assert store.release_by_order("second") == 1_000_000
    assert store.global_notional == 0
