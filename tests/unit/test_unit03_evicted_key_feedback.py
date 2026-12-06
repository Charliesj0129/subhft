"""A live order's reservation must survive duplicate-key rejection."""

import asyncio
from types import SimpleNamespace

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side, StormGuardState
from hft_platform.gateway.channel import IntentEnvelope, LocalIntentChannel, TypedIntentEnvelope, TypedIntentView
from hft_platform.gateway.dedup import IdempotencyStore
from hft_platform.gateway.exposure import ExposureKey, ExposureStore
from hft_platform.gateway.policy import GatewayPolicy
from hft_platform.gateway.service import GatewayService


@pytest.mark.asyncio
@pytest.mark.parametrize("typed", [False, True])
@pytest.mark.parametrize("scenario", ["normal", "halt", "channel_expiry", "dedup_capacity"])
async def test_evicted_duplicate_key_does_not_release_live_pending_slot(typed, scenario):
    intent = OrderIntent(
        intent_id=1,
        strategy_id="s",
        symbol="TX",
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=1_000_000,
        qty=1,
        tif=TIF.LIMIT,
        idempotency_key="live",
    )
    exposure = ExposureStore()
    assert exposure.check_and_update(ExposureKey("default", "s", "TX"), intent, order_key="live") == (True, "OK")
    dedup = IdempotencyStore(window_size=1, persist_enabled=False)
    assert dedup.check_or_reserve("live") is None
    dedup.commit("live", True, "OK", 1)
    assert dedup.check_or_reserve("other") is None
    if scenario != "dedup_capacity":
        dedup.commit("other", True, "OK", 2)
    feedback = asyncio.Queue()
    policy = GatewayPolicy()
    policy._startup_holdoff_until = 0
    service = GatewayService(
        channel=LocalIntentChannel(maxsize=2),
        risk_engine=SimpleNamespace(typed_frame_view=lambda f: TypedIntentView(*f[1:])),
        order_adapter=SimpleNamespace(),
        exposure_store=exposure,
        dedup_store=dedup,
        storm_guard=SimpleNamespace(state=StormGuardState.HALT if scenario == "halt" else StormGuardState.NORMAL),
        policy=policy,
        rejection_sink=feedback,
    )
    service._metrics_enabled = False
    if typed:
        frame = (
            "typed_intent_v1",
            1,
            "s",
            "TX",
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
            "live",
            0,
            0,
            "LMT",
        )
        envelope = TypedIntentEnvelope(payload=frame, enqueued_ns=0, ack_token="live")
    else:
        envelope = IntentEnvelope(intent=intent, enqueued_ns=0, ack_token="live")
    if scenario == "channel_expiry":
        service._on_channel_ttl_expired(envelope)
    else:
        await service._process_envelope(envelope)
    assert feedback.empty()
    assert exposure.global_notional == 1_000_000
    assert dedup._records["other"].approved is (None if scenario == "dedup_capacity" else True)
