"""Gateway feedback must not release a different live order's pending slot."""

import asyncio
from types import SimpleNamespace

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side, StormGuardState
from hft_platform.gateway.channel import IntentEnvelope, LocalIntentChannel, TypedIntentEnvelope
from hft_platform.gateway.dedup import IdempotencyStore
from hft_platform.gateway.exposure import ExposureStore
from hft_platform.gateway.policy import GatewayPolicy
from hft_platform.gateway.service import GatewayService


def make_intent(intent_type):
    return OrderIntent(
        intent_id=1,
        strategy_id="s",
        symbol="TX",
        intent_type=intent_type,
        side=Side.BUY,
        price=1_000_000,
        qty=1,
        tif=TIF.LIMIT,
        idempotency_key="first",
        target_order_id="original" if intent_type == IntentType.AMEND else "",
    )


class RejectRisk:
    def evaluate(self, intent):
        return SimpleNamespace(approved=False, reason_code="TEST_REJECT", intent=intent)


def make_service():
    feedback = asyncio.Queue()
    policy = GatewayPolicy()
    policy._startup_holdoff_until = 0
    dedup = IdempotencyStore(persist_enabled=False)
    service = GatewayService(
        channel=LocalIntentChannel(maxsize=2),
        risk_engine=RejectRisk(),
        order_adapter=SimpleNamespace(),
        exposure_store=ExposureStore(),
        dedup_store=dedup,
        storm_guard=SimpleNamespace(state=StormGuardState.NORMAL),
        policy=policy,
        rejection_sink=feedback,
    )
    service._metrics_enabled = False
    return service, dedup, feedback


@pytest.mark.asyncio
@pytest.mark.parametrize("intent_type", [IntentType.NEW, IntentType.AMEND, IntentType.CANCEL, IntentType.FORCE_FLAT])
async def test_risk_rejection_feedback_releases_only_new_order_slot(intent_type):
    service, _, feedback = make_service()
    intent = make_intent(intent_type)
    await service._process_envelope(IntentEnvelope(intent=intent, enqueued_ns=0, ack_token="first"))
    if intent_type == IntentType.NEW:
        assert feedback.get_nowait().reason_code == "TEST_REJECT"
    assert feedback.empty()


@pytest.mark.asyncio
async def test_inflight_duplicate_does_not_release_original_order_slot():
    service, dedup, feedback = make_service()
    assert dedup.check_or_reserve("first") is None
    intent = make_intent(IntentType.NEW)
    await service._process_envelope(IntentEnvelope(intent=intent, enqueued_ns=0, ack_token="first"))
    assert feedback.empty()
    assert dedup.check_or_reserve("first").approved is None


@pytest.mark.parametrize("intent_type", [IntentType.NEW, IntentType.AMEND, IntentType.CANCEL, IntentType.FORCE_FLAT])
@pytest.mark.parametrize("typed", [False, True])
def test_channel_expiry_feedback_releases_only_new_order_slot(intent_type, typed):
    service, _, feedback = make_service()
    intent = make_intent(intent_type)
    if typed:
        frame = (
            "typed_intent_v1",
            intent.intent_id,
            intent.strategy_id,
            intent.symbol,
            int(intent_type),
            int(intent.side),
            intent.price,
            intent.qty,
            int(intent.tif),
            intent.target_order_id or "",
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
    service._on_channel_ttl_expired(envelope)
    if intent_type == IntentType.NEW:
        assert feedback.get_nowait().reason_code == "CHANNEL_TTL_EXPIRED"
    assert feedback.empty()


@pytest.mark.parametrize("typed", [False, True])
def test_expired_duplicate_does_not_release_original_order_slot(typed):
    service, dedup, feedback = make_service()
    assert dedup.check_or_reserve("first") is None
    intent = make_intent(IntentType.NEW)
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
            "first",
            0,
            0,
            "LMT",
        )
        envelope = TypedIntentEnvelope(payload=frame, enqueued_ns=0, ack_token="first")
    else:
        envelope = IntentEnvelope(intent=intent, enqueued_ns=0, ack_token="first")
    service._on_channel_ttl_expired(envelope)
    assert feedback.empty()
    assert dedup.check_or_reserve("first").approved is None


def test_expired_new_repeated_before_dispatch_releases_once():
    service, dedup, feedback = make_service()
    envelope = IntentEnvelope(intent=make_intent(IntentType.NEW), enqueued_ns=0, ack_token="first")
    service._on_channel_ttl_expired(envelope)
    service._on_channel_ttl_expired(envelope)
    assert feedback.get_nowait().reason_code == "CHANNEL_TTL_EXPIRED"
    assert feedback.empty()
    assert dedup.check_or_reserve("first").reason_code == "CHANNEL_TTL_EXPIRED"


@pytest.mark.parametrize("typed", [False, True])
def test_expired_unkeyed_new_does_not_release_unknown_pending_slot(typed):
    service, _, feedback = make_service()
    intent = make_intent(IntentType.NEW)
    intent.idempotency_key = ""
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
            "",
            0,
            0,
            "LMT",
        )
        envelope = TypedIntentEnvelope(payload=frame, enqueued_ns=0, ack_token="")
    else:
        envelope = IntentEnvelope(intent=intent, enqueued_ns=0, ack_token="")
    service._on_channel_ttl_expired(envelope)
    service._on_channel_ttl_expired(envelope)
    assert feedback.empty()
