"""A command build failure occurs before any order reaches the adapter."""

import asyncio
from types import SimpleNamespace

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side, StormGuardState
from hft_platform.gateway.channel import IntentEnvelope, LocalIntentChannel, TypedIntentEnvelope, typed_frame_to_view
from hft_platform.gateway.dedup import IdempotencyStore
from hft_platform.gateway.exposure import ExposureKey, ExposureStore
from hft_platform.gateway.policy import GatewayPolicy
from hft_platform.gateway.service import GatewayService


class BuildFailureRisk:
    def __init__(self, fail_at="build"):
        self.fail_at = fail_at

    def evaluate(self, intent):
        if self.fail_at == "evaluate":
            raise RuntimeError("risk evaluation failed")
        return SimpleNamespace(approved=True, intent=intent)

    def create_command(self, intent):
        raise RuntimeError("command build failed")


class TypedBuildFailureRisk(BuildFailureRisk):
    def typed_frame_view(self, frame):
        return typed_frame_to_view(frame)

    def evaluate_typed_frame(self, frame, intent_view):
        return self.evaluate(intent_view)

    def create_command_from_typed_frame(self, frame, intent_view):
        raise RuntimeError("command build failed")


@pytest.mark.asyncio
@pytest.mark.parametrize("typed", [False, True])
@pytest.mark.parametrize("fail_at", ["build", "evaluate"])
async def test_unkeyed_amend_local_refusal_releases_its_reservation(typed, fail_at):
    store = ExposureStore()
    key = ExposureKey("default", "s", "TX")
    assert store.check_and_update_typed(key, intent_type=IntentType.NEW, price=100, qty=1, order_key="order")[0]
    intent = OrderIntent(
        intent_id=2,
        strategy_id="s",
        symbol="TX",
        intent_type=IntentType.AMEND,
        side=Side.BUY,
        price=200,
        qty=1,
        target_order_id="order",
    )
    policy = GatewayPolicy()
    policy._startup_holdoff_until = 0
    service = GatewayService(
        channel=LocalIntentChannel(maxsize=2),
        risk_engine=TypedBuildFailureRisk(fail_at) if typed else BuildFailureRisk(fail_at),
        order_adapter=SimpleNamespace(),
        exposure_store=store,
        dedup_store=IdempotencyStore(persist_enabled=False),
        storm_guard=SimpleNamespace(state=StormGuardState.NORMAL),
        policy=policy,
    )
    service._metrics_enabled = False
    if typed:
        frame = (
            "typed_intent_v1",
            2,
            "s",
            "TX",
            int(IntentType.AMEND),
            int(Side.BUY),
            200,
            1,
            int(TIF.LIMIT),
            "order",
            0,
            0,
            "",
            "",
            "",
            0,
            0,
            "LMT",
        )
        envelope = TypedIntentEnvelope(payload=frame, enqueued_ns=0, ack_token="amend")
    else:
        envelope = IntentEnvelope(intent=intent, enqueued_ns=0, ack_token="amend")
    with pytest.raises(RuntimeError, match="command build failed|risk evaluation failed"):
        await service._process_envelope(envelope)
    assert store.global_notional == 100


@pytest.mark.asyncio
@pytest.mark.parametrize("intent_type", [IntentType.NEW, IntentType.AMEND])
@pytest.mark.parametrize("typed", [False, True])
@pytest.mark.parametrize("fail_at", ["build", "evaluate"])
async def test_pre_dispatch_failure_releases_only_its_own_reservation(intent_type, typed, fail_at) -> None:
    store = ExposureStore(global_max_notional=3_000_000)
    exp_key = ExposureKey("default", "s", "TX")
    assert store.check_and_update_typed(
        exp_key, intent_type=int(IntentType.NEW), price=1_000_000, qty=1, order_key="unknown"
    ) == (True, "OK")
    intent = OrderIntent(
        intent_id=2,
        strategy_id="s",
        symbol="TX",
        intent_type=intent_type,
        side=Side.BUY,
        price=2_000_000,
        qty=1,
        tif=TIF.LIMIT,
        idempotency_key="build-failure",
        target_order_id="unknown" if intent_type == IntentType.AMEND else "",
    )
    dedup = IdempotencyStore(persist_enabled=False)
    feedback = asyncio.Queue()
    policy = GatewayPolicy()
    policy._startup_holdoff_until = 0
    service = GatewayService(
        channel=LocalIntentChannel(maxsize=2),
        risk_engine=TypedBuildFailureRisk(fail_at) if typed else BuildFailureRisk(fail_at),
        order_adapter=SimpleNamespace(),
        exposure_store=store,
        dedup_store=dedup,
        storm_guard=SimpleNamespace(state=StormGuardState.NORMAL),
        policy=policy,
        rejection_sink=feedback,
    )
    service._metrics_enabled = False
    if typed:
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
            intent.target_order_id or "",
            intent.timestamp_ns,
            intent.source_ts_ns,
            intent.reason,
            intent.trace_id,
            intent.idempotency_key,
            intent.ttl_ns,
            intent.decision_price,
            intent.price_type,
        )
        envelope = TypedIntentEnvelope(payload=frame, enqueued_ns=0, ack_token="build-failure")
    else:
        envelope = IntentEnvelope(intent=intent, enqueued_ns=0, ack_token="build-failure")
    with pytest.raises(RuntimeError, match="command build failed|risk evaluation failed"):
        await service._process_envelope(envelope)
    assert store.global_notional == 1_000_000
    record = dedup.check_or_reserve("build-failure")
    if intent_type == IntentType.NEW:
        assert record is not None and record.approved is False
    else:
        assert record is None
    assert store.release_by_order("unknown") == 1_000_000
    if intent_type == IntentType.NEW:
        rejection = feedback.get_nowait()
        assert rejection.reason_code == ("command_build_failed" if fail_at == "build" else "risk_evaluation_failed")
        assert rejection.intent_id == intent.intent_id
        assert rejection.side == Side.BUY
    assert feedback.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize("typed", [False, True])
@pytest.mark.parametrize("fail_at", ["build", "evaluate"])
async def test_new_pre_dispatch_failure_replay_releases_pending_once(typed, fail_at) -> None:
    feedback = asyncio.Queue()
    policy = GatewayPolicy()
    policy._startup_holdoff_until = 0
    store = ExposureStore()
    dedup = IdempotencyStore(persist_enabled=False)
    service = GatewayService(
        channel=LocalIntentChannel(maxsize=2),
        risk_engine=TypedBuildFailureRisk(fail_at) if typed else BuildFailureRisk(fail_at),
        order_adapter=SimpleNamespace(),
        exposure_store=store,
        dedup_store=dedup,
        storm_guard=SimpleNamespace(state=StormGuardState.NORMAL),
        policy=policy,
        rejection_sink=feedback,
    )
    service._metrics_enabled = False
    intent = OrderIntent(
        intent_id=2,
        strategy_id="s",
        symbol="TX",
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=1_000_000,
        qty=1,
        tif=TIF.LIMIT,
        idempotency_key="replay",
    )
    if typed:
        frame = (
            "typed_intent_v1",
            2,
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
            "replay",
            0,
            0,
            "LMT",
        )
        envelope = TypedIntentEnvelope(payload=frame, enqueued_ns=0, ack_token="replay")
    else:
        envelope = IntentEnvelope(intent=intent, enqueued_ns=0, ack_token="replay")
    with pytest.raises(RuntimeError):
        await service._process_envelope(envelope)
    assert feedback.get_nowait().intent_id == 2
    replay_error = None
    try:
        await service._process_envelope(envelope)
    except RuntimeError as exc:
        replay_error = exc
    assert feedback.empty()
    assert replay_error is None
    assert store.global_notional == 0
