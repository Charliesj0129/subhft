"""A false adapter result does not prove the broker never saw a NEW."""

from types import SimpleNamespace

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side, StormGuardState
from hft_platform.gateway.channel import IntentEnvelope, LocalIntentChannel, TypedIntentEnvelope, TypedIntentView
from hft_platform.gateway.dedup import IdempotencyStore
from hft_platform.gateway.exposure import ExposureKey, ExposureStore
from hft_platform.gateway.policy import GatewayPolicy
from hft_platform.gateway.service import GatewayService


class Risk:
    def typed_frame_view(self, frame):
        return TypedIntentView(*frame[1:])

    def evaluate(self, intent):
        return SimpleNamespace(approved=True, intent=intent)

    def create_command(self, intent):
        return SimpleNamespace(cmd_id=1, intent=intent)


class AmbiguousAdapter:
    running = True

    async def execute(self, cmd):
        return False

    def _has_phantom_for(self, intent):
        return False


@pytest.mark.asyncio
@pytest.mark.parametrize("typed", [False, True])
async def test_false_dispatch_without_authoritative_outcome_keeps_exposure(typed):
    store = ExposureStore(global_max_notional=100)
    policy = GatewayPolicy()
    policy._startup_holdoff_until = 0
    dedup = IdempotencyStore(window_size=1, persist_enabled=False)
    service = GatewayService(
        channel=LocalIntentChannel(maxsize=2),
        risk_engine=Risk(),
        order_adapter=AmbiguousAdapter(),
        exposure_store=store,
        dedup_store=dedup,
        storm_guard=SimpleNamespace(state=StormGuardState.NORMAL),
        policy=policy,
    )
    service._metrics_enabled = False
    intent = OrderIntent(
        intent_id=1,
        strategy_id="s",
        symbol="TX",
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=100,
        qty=1,
        tif=TIF.LIMIT,
        idempotency_key="first",
    )
    if typed:
        frame = (
            "typed_intent_v1",
            1,
            "s",
            "TX",
            int(IntentType.NEW),
            int(Side.BUY),
            100,
            1,
            int(TIF.LIMIT),
            "",
            0,
            0,
            "",
            "",
            "first",
            0,
            0,
            "LMT",
        )
        envelope = TypedIntentEnvelope(payload=frame, enqueued_ns=0, ack_token="first")
    else:
        envelope = IntentEnvelope(intent=intent, enqueued_ns=0, ack_token="first")
    await service._process_envelope(envelope)
    assert store.global_notional == 100
    assert store.has_order("first")
    assert dedup.check_or_reserve_protected("first").approved is None
    assert dedup.check_or_reserve_protected("other").reason_code == "DEDUP_CAPACITY"
    assert store.check_and_update_typed(
        ExposureKey("default", "s", "TX"), intent_type=IntentType.NEW, price=1, qty=1, order_key="second"
    ) == (False, "GLOBAL_EXPOSURE_LIMIT")
