"""A duplicate rejection must not release another order's reservation."""

from unittest.mock import MagicMock

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.gateway.channel import TypedIntentEnvelope, typed_frame_to_view
from hft_platform.gateway.dedup import IdempotencyStore
from hft_platform.gateway.exposure import ExposureKey, ExposureStore
from hft_platform.gateway.service import GatewayService


@pytest.mark.parametrize("typed", [False, True])
def test_duplicate_release_preserves_other_order(typed):
    store = ExposureStore(global_max_notional=2_000_000)
    key = ExposureKey("account", "strategy", "TXF")
    for order_key in ("first", "second"):
        ok, _ = store.check_and_update_typed(
            key, intent_type=int(IntentType.NEW), price=1_000_000, qty=1, order_key=order_key
        )
        assert ok
    intent = OrderIntent(
        intent_id=1,
        strategy_id="strategy",
        symbol="TXF",
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=1_000_000,
        qty=1,
        tif=TIF.LIMIT,
    )
    for _ in range(2):
        if typed:
            store.release_exposure_typed(
                key, intent_type=int(IntentType.NEW), price=1_000_000, qty=1, order_key="first"
            )
        else:
            store.release_exposure(key, intent, order_key="first")
    assert store.global_notional == 1_000_000
    assert store.release_by_order("second") == 1_000_000
    assert store.global_notional == 0


@pytest.mark.parametrize("price,qty", [(-1_000_000, 1), (1_000_000, -1), (0, 1), (1_000_000, 0)])
def test_invalid_order_preserves_existing_exposure(price, qty):
    store = ExposureStore(global_max_notional=1_000_000)
    key = ExposureKey("account", "strategy", "TXF")
    assert store.check_and_update_typed(
        key, intent_type=int(IntentType.NEW), price=1_000_000, qty=1, order_key="first"
    )[0]
    ok, _ = store.check_and_update_typed(key, intent_type=int(IntentType.NEW), price=price, qty=qty, order_key="bad")
    assert not ok
    assert store.global_notional == 1_000_000


@pytest.mark.asyncio
async def test_typed_risk_error_removes_only_its_reservation():
    store = ExposureStore(global_max_notional=3_000_000)
    key = ExposureKey("default", "strategy", "TXF")
    assert store.check_and_update_typed(
        key, intent_type=int(IntentType.NEW), price=1_000_000, qty=1, order_key="other"
    )[0]
    risk = MagicMock()
    risk.typed_frame_view.side_effect = typed_frame_to_view
    risk.evaluate_typed_frame.side_effect = RuntimeError("risk unavailable")
    policy = MagicMock()
    policy.gate_typed.return_value = (True, "OK")
    service = GatewayService(
        channel=MagicMock(),
        risk_engine=risk,
        order_adapter=MagicMock(),
        exposure_store=store,
        dedup_store=IdempotencyStore(persist_enabled=False),
        storm_guard=MagicMock(state=0),
        policy=policy,
    )
    frame = (
        "typed_intent_v1",
        1,
        "strategy",
        "TXF",
        int(IntentType.NEW),
        int(Side.BUY),
        1_000_000,
        1,
        int(TIF.LIMIT),
        "",
        0,
        0,
        "",
        "",
        "bad",
        0,
        0,
        "LMT",
    )
    with pytest.raises(RuntimeError, match="risk unavailable"):
        await service._process_envelope(TypedIntentEnvelope(payload=frame, enqueued_ns=0, ack_token="bad"))
    assert store.global_notional == 1_000_000
    assert store.release_by_order("bad") == 0
    assert store.release_by_order("other") == 1_000_000
    assert store.global_notional == 0
