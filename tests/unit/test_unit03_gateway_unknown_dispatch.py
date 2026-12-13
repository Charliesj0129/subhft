"""Unknown dispatch outcomes must keep their gateway reservation."""

from types import SimpleNamespace

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side, StormGuardState
from hft_platform.gateway.channel import IntentEnvelope, LocalIntentChannel
from hft_platform.gateway.dedup import IdempotencyStore
from hft_platform.gateway.exposure import ExposureKey, ExposureStore
from hft_platform.gateway.policy import GatewayPolicy
from hft_platform.gateway.service import GatewayService


class UnknownAdapter:
    def __init__(self, raises: bool) -> None:
        self.raises = raises

    async def execute(self, cmd) -> bool:
        if self.raises:
            raise RuntimeError("unknown dispatch outcome")
        return False

    def _has_phantom_for(self, intent) -> bool:
        return True


class SynchronousAdapter(UnknownAdapter):
    running = False

    def _has_phantom_for(self, intent) -> bool:
        return False


class ApprovingRisk:
    def evaluate(self, intent):
        return SimpleNamespace(approved=True, intent=intent)

    def create_command(self, intent):
        return SimpleNamespace(cmd_id=1, intent=intent)


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter", [UnknownAdapter(False), UnknownAdapter(True), SynchronousAdapter(False)])
async def test_unknown_dispatch_retains_reservation_and_dedup(adapter: UnknownAdapter) -> None:
    intent = OrderIntent(
        intent_id=1,
        strategy_id="s",
        symbol="TX",
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=1_000_000,
        qty=1,
        tif=TIF.LIMIT,
        idempotency_key="first",
    )
    store = ExposureStore(global_max_notional=1_000_000)
    dedup = IdempotencyStore(persist_enabled=False)
    policy = GatewayPolicy()
    policy._startup_holdoff_until = 0
    service = GatewayService(
        channel=LocalIntentChannel(maxsize=2),
        risk_engine=ApprovingRisk(),
        order_adapter=adapter,
        exposure_store=store,
        dedup_store=dedup,
        storm_guard=SimpleNamespace(state=StormGuardState.NORMAL),
        policy=policy,
    )
    service._metrics_enabled = False
    envelope = IntentEnvelope(intent=intent, enqueued_ns=0, ack_token="first")
    if adapter.raises:
        with pytest.raises(RuntimeError, match="unknown dispatch outcome"):
            await service._process_envelope(envelope)
    else:
        await service._process_envelope(envelope)
    assert store.global_notional == 1_000_000
    assert dedup.check_or_reserve("first") is not None
    assert store.check_and_update_typed(
        ExposureKey("default", "s", "TX"),
        intent_type=int(IntentType.NEW),
        price=1_000_000,
        qty=1,
        order_key="second",
    ) == (False, "GLOBAL_EXPOSURE_LIMIT")


@pytest.mark.asyncio
async def test_failed_amend_keeps_increase_until_outcome_is_known() -> None:
    intent = OrderIntent(
        intent_id=2,
        strategy_id="s",
        symbol="TX",
        intent_type=IntentType.AMEND,
        side=Side.BUY,
        price=2_000_000,
        qty=1,
        tif=TIF.LIMIT,
        idempotency_key="amend",
        target_order_id="first",
    )
    store = ExposureStore(global_max_notional=2_000_000)
    key = ExposureKey("default", "s", "TX")
    assert store.check_and_update_typed(
        key, intent_type=int(IntentType.NEW), price=1_000_000, qty=1, order_key="first"
    ) == (True, "OK")
    policy = GatewayPolicy()
    policy._startup_holdoff_until = 0
    service = GatewayService(
        channel=LocalIntentChannel(maxsize=2),
        risk_engine=ApprovingRisk(),
        order_adapter=UnknownAdapter(False),
        exposure_store=store,
        dedup_store=IdempotencyStore(persist_enabled=False),
        storm_guard=SimpleNamespace(state=StormGuardState.NORMAL),
        policy=policy,
    )
    service._metrics_enabled = False
    await service._process_envelope(IntentEnvelope(intent=intent, enqueued_ns=0, ack_token="amend"))
    assert store.global_notional == 2_000_000
    assert store.check_and_update_typed(
        key, intent_type=int(IntentType.NEW), price=1_000_000, qty=1, order_key="second"
    ) == (False, "GLOBAL_EXPOSURE_LIMIT")
