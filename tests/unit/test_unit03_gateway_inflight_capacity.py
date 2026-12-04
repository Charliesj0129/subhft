"""A full dedup window must not evict a broker dispatch still in flight."""

import asyncio
from types import SimpleNamespace

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side, StormGuardState
from hft_platform.gateway.channel import IntentEnvelope, LocalIntentChannel
from hft_platform.gateway.dedup import IdempotencyStore
from hft_platform.gateway.exposure import ExposureStore
from hft_platform.gateway.policy import GatewayPolicy
from hft_platform.gateway.service import GatewayService


class Risk:
    def evaluate(self, intent):
        return SimpleNamespace(approved=True, intent=intent)

    def create_command(self, intent):
        return SimpleNamespace(cmd_id=intent.intent_id, intent=intent)


class PausedAdapter:
    def __init__(self):
        self.started = asyncio.Event()
        self.resume = asyncio.Event()
        self.keys = []

    async def execute(self, cmd):
        self.keys.append(cmd.intent.idempotency_key)
        self.started.set()
        await self.resume.wait()
        return True


@pytest.mark.asyncio
@pytest.mark.parametrize("second_type", [IntentType.NEW, IntentType.CANCEL, IntentType.FORCE_FLAT])
async def test_inflight_dedup_capacity_prevents_duplicate_dispatch(second_type: IntentType) -> None:
    adapter = PausedAdapter()
    policy = GatewayPolicy()
    policy._startup_holdoff_until = 0
    policy.set_halt()
    service = GatewayService(
        channel=LocalIntentChannel(maxsize=3),
        risk_engine=Risk(),
        order_adapter=adapter,
        exposure_store=ExposureStore(),
        dedup_store=IdempotencyStore(window_size=1, persist_enabled=False),
        storm_guard=SimpleNamespace(state=StormGuardState.NORMAL),
        policy=policy,
    )
    service._metrics_enabled = False

    def envelope(key, intent_id, intent_type=IntentType.NEW):
        intent = OrderIntent(
            intent_id=intent_id,
            strategy_id="s",
            symbol="TX",
            intent_type=intent_type,
            side=Side.BUY,
            price=1_000_000,
            qty=1,
            tif=TIF.LIMIT,
            idempotency_key=key,
        )
        return IntentEnvelope(intent=intent, enqueued_ns=0, ack_token=key)

    first = asyncio.create_task(service._process_envelope(envelope("first", 1, IntentType.CANCEL)))
    await adapter.started.wait()
    second = asyncio.create_task(service._process_envelope(envelope("second", 2, second_type)))
    await asyncio.sleep(0)
    duplicate = asyncio.create_task(service._process_envelope(envelope("first", 1, IntentType.CANCEL)))
    await asyncio.sleep(0)
    adapter.resume.set()
    await asyncio.gather(first, second, duplicate)
    assert adapter.keys.count("first") == 1
    assert adapter.keys == (["first"] if second_type == IntentType.NEW else ["first", "second"])
    assert service._dedup.check_or_reserve("first").approved is True


@pytest.mark.asyncio
async def test_capacity_refusal_releases_pending_once_per_refusal():
    adapter = PausedAdapter()
    dedup = IdempotencyStore(window_size=1, persist_enabled=False)
    assert dedup.check_or_reserve_protected("original") is None
    feedback = asyncio.Queue()
    policy = GatewayPolicy()
    policy._startup_holdoff_until = 0
    service = GatewayService(
        channel=LocalIntentChannel(maxsize=2),
        risk_engine=Risk(),
        order_adapter=adapter,
        exposure_store=ExposureStore(),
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
        idempotency_key="other",
    )
    envelope = IntentEnvelope(intent=intent, enqueued_ns=0, ack_token="other")
    for refusals_so_far in (1, 2):
        await service._process_envelope(envelope)
        assert feedback.qsize() == refusals_so_far
    released = feedback.get_nowait()
    assert (released.intent_id, released.strategy_id, released.symbol) == (2, "s", "TX")
    assert (released.side, released.reason_code, released.was_approved) == (Side.BUY, "DEDUP_CAPACITY", False)
    assert dedup.check_or_reserve_protected("original").approved is None


@pytest.mark.asyncio
async def test_active_reservation_replay_commits_refusal_after_dedup_eviction():
    adapter = PausedAdapter()
    adapter.resume.set()
    dedup = IdempotencyStore(window_size=1, persist_enabled=False)
    exposure = ExposureStore()
    feedback = asyncio.Queue()
    policy = GatewayPolicy()
    policy._startup_holdoff_until = 0
    service = GatewayService(
        channel=LocalIntentChannel(maxsize=3),
        risk_engine=Risk(),
        order_adapter=adapter,
        exposure_store=exposure,
        dedup_store=dedup,
        storm_guard=SimpleNamespace(state=StormGuardState.NORMAL),
        policy=policy,
        rejection_sink=feedback,
    )
    service._metrics_enabled = False

    def envelope(key, intent_id):
        intent = OrderIntent(
            intent_id=intent_id,
            strategy_id="s",
            symbol="TX",
            intent_type=IntentType.NEW,
            side=Side.BUY,
            price=1_000_000,
            qty=1,
            idempotency_key=key,
        )
        return IntentEnvelope(intent=intent, enqueued_ns=0, ack_token=key)

    first = envelope("first", 1)
    await service._process_envelope(first)
    await service._process_envelope(envelope("second", 2))
    assert "first" not in dedup._records
    assert exposure.global_notional == 2_000_000

    await service._process_envelope(first)
    assert dedup._records["first"].approved is False
    assert dedup._records["first"].reason_code == "ORDER_ALREADY_RESERVED"
    await service._process_envelope(first)

    assert adapter.keys == ["first", "second"]
    assert service._dedup_hits == 1
    assert service._rejected == 2
    assert exposure.global_notional == 2_000_000
    assert feedback.empty()
