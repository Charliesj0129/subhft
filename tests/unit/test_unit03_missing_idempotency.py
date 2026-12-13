"""Unkeyed requests remain available for existing strategy producers."""

import asyncio
from types import SimpleNamespace

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side, StormGuardState
from hft_platform.gateway.channel import IntentEnvelope, LocalIntentChannel, TypedIntentEnvelope, TypedIntentView
from hft_platform.gateway.dedup import IdempotencyStore
from hft_platform.gateway.exposure import ExposureStore
from hft_platform.gateway.policy import GatewayPolicy
from hft_platform.gateway.service import GatewayService


class Risk:
    def typed_frame_view(self, frame):
        return TypedIntentView(*frame[1:])

    def evaluate(self, intent):
        return SimpleNamespace(approved=True, intent=intent)

    def create_command(self, intent):
        return SimpleNamespace(cmd_id=1, intent=intent)


class Adapter:
    def __init__(self):
        self.calls = 0

    async def execute(self, cmd):
        self.calls += 1
        return True


@pytest.mark.asyncio
@pytest.mark.parametrize("typed", [False, True])
@pytest.mark.parametrize("kind", [IntentType.NEW, IntentType.AMEND, IntentType.CANCEL, IntentType.FORCE_FLAT])
async def test_missing_idempotency_key_allows_new_amend_and_exits(typed, kind):
    adapter = Adapter()
    exposure = ExposureStore()
    policy = GatewayPolicy()
    policy._startup_holdoff_until = 0
    service = GatewayService(
        channel=LocalIntentChannel(maxsize=2),
        risk_engine=Risk(),
        order_adapter=adapter,
        exposure_store=exposure,
        dedup_store=IdempotencyStore(persist_enabled=False),
        storm_guard=SimpleNamespace(state=StormGuardState.NORMAL),
        policy=policy,
    )
    service._metrics_enabled = False
    feedback = asyncio.Queue()
    service.set_rejection_sink(feedback)
    intent = OrderIntent(
        intent_id=1,
        strategy_id="s",
        symbol="TX",
        intent_type=kind,
        side=Side.BUY,
        price=1_000_000,
        qty=1,
        tif=TIF.LIMIT,
        idempotency_key="",
        target_order_id="original",
    )
    if typed:
        frame = (
            "typed_intent_v1",
            1,
            "s",
            "TX",
            int(kind),
            int(Side.BUY),
            1_000_000,
            1,
            int(TIF.LIMIT),
            "original",
            0,
            0,
            "",
            "",
            "",
            0,
            0,
            "LMT",
        )
        envelope = TypedIntentEnvelope(payload=frame, enqueued_ns=0, ack_token="1")
    else:
        envelope = IntentEnvelope(intent=intent, enqueued_ns=0, ack_token="1")
    await service._process_envelope(envelope)
    if kind == IntentType.AMEND:
        await service._process_envelope(envelope)
    assert adapter.calls == (2 if kind == IntentType.AMEND else 1)
    assert exposure.global_notional == (1_000_000 if kind in (IntentType.NEW, IntentType.AMEND) else 0)
    assert feedback.empty()
