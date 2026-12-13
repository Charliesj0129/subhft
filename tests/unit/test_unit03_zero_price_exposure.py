"""An unpriced NEW cannot consume a zero notional under an exposure cap."""

from types import SimpleNamespace

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side, StormGuardState
from hft_platform.gateway.channel import IntentEnvelope, LocalIntentChannel, TypedIntentEnvelope, TypedIntentView
from hft_platform.gateway.dedup import IdempotencyStore
from hft_platform.gateway.exposure import ExposureKey, ExposureStore
from hft_platform.gateway.policy import GatewayPolicy
from hft_platform.gateway.service import GatewayService


class ApprovingRisk:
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
@pytest.mark.parametrize("price_type", ["MKT", "MKP"])
@pytest.mark.parametrize("price", [0, 10])
async def test_unpriced_new_cannot_bypass_full_unknown_exposure_limit(typed, price_type, price):
    store = ExposureStore(global_max_notional=100)
    unknown = 100 - price
    assert store.check_and_update_typed(
        ExposureKey("default", "s", "TX"), intent_type=IntentType.NEW, price=unknown, qty=1, order_key="unknown"
    ) == (True, "OK")
    adapter = Adapter()
    policy = GatewayPolicy()
    policy._startup_holdoff_until = 0
    service = GatewayService(
        channel=LocalIntentChannel(maxsize=2),
        risk_engine=ApprovingRisk(),
        order_adapter=adapter,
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
            int(IntentType.NEW),
            int(Side.BUY),
            price,
            1,
            int(TIF.LIMIT),
            "",
            0,
            0,
            "",
            "",
            "unpriced",
            0,
            0,
            price_type,
        )
        envelope = TypedIntentEnvelope(payload=frame, enqueued_ns=0, ack_token="unpriced")
    else:
        intent = OrderIntent(
            intent_id=2,
            strategy_id="s",
            symbol="TX",
            intent_type=IntentType.NEW,
            side=Side.BUY,
            price=price,
            qty=1,
            tif=TIF.LIMIT,
            idempotency_key="unpriced",
            price_type=price_type,
        )
        envelope = IntentEnvelope(intent=intent, enqueued_ns=0, ack_token="unpriced")
    await service._process_envelope(envelope)
    assert adapter.calls == 0
    assert store.global_notional == unknown
    assert not store.has_order("unpriced")


@pytest.mark.parametrize("intent_type", [IntentType.CANCEL, IntentType.FORCE_FLAT])
def test_market_safety_exit_bypasses_notional_check(intent_type):
    store = ExposureStore(global_max_notional=100)
    assert store.check_and_update_typed(
        ExposureKey("default", "s", "TX"),
        intent_type=intent_type,
        price=0,
        qty=1,
        price_type="MKT",
    ) == (True, "OK")
    assert store.global_notional == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("typed", [False, True])
async def test_unpriced_amend_cannot_change_an_unknown_order(typed):
    store = ExposureStore(global_max_notional=100)
    assert store.check_and_update_typed(
        ExposureKey("default", "s", "TX"), intent_type=IntentType.NEW, price=100, qty=1, order_key="unknown"
    ) == (True, "OK")
    adapter = Adapter()
    policy = GatewayPolicy()
    policy._startup_holdoff_until = 0
    service = GatewayService(
        channel=LocalIntentChannel(maxsize=2),
        risk_engine=ApprovingRisk(),
        order_adapter=adapter,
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
            0,
            1,
            int(TIF.LIMIT),
            "unknown",
            0,
            0,
            "",
            "",
            "amend",
            0,
            0,
            "LMT",
        )
        envelope = TypedIntentEnvelope(payload=frame, enqueued_ns=0, ack_token="amend")
    else:
        intent = OrderIntent(
            intent_id=2,
            strategy_id="s",
            symbol="TX",
            intent_type=IntentType.AMEND,
            side=Side.BUY,
            price=0,
            qty=1,
            tif=TIF.LIMIT,
            idempotency_key="amend",
            target_order_id="unknown",
        )
        envelope = IntentEnvelope(intent=intent, enqueued_ns=0, ack_token="amend")
    await service._process_envelope(envelope)
    assert adapter.calls == 0
    assert store.global_notional == 100
    assert store.has_order("unknown")
