"""A smaller restart window retains records until new capacity is needed."""

from types import SimpleNamespace

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side, StormGuardState
from hft_platform.gateway.channel import IntentEnvelope, LocalIntentChannel
from hft_platform.gateway.dedup import IdempotencyStore
from hft_platform.gateway.exposure import ExposureStore
from hft_platform.gateway.policy import GatewayPolicy
from hft_platform.gateway.service import GatewayService


def test_smaller_reload_refuses_when_inflight_records_prevent_capacity(tmp_path):
    path = str(tmp_path / "dedup.jsonl")
    before = IdempotencyStore(window_size=3, persist_enabled=True, persist_path=path)
    for key in ("first", "second", "done"):
        assert before.check_or_reserve_protected(key) is None
    before.commit("done", True, "sent", 1)
    before.persist()
    after = IdempotencyStore(window_size=1, persist_enabled=True, persist_path=path)
    after.load()
    assert after.check_or_reserve_protected("new").reason_code == "DEDUP_CAPACITY"
    assert after.size() == 3
    assert after.check_or_reserve_protected("first").approved is None
    assert after.check_or_reserve_protected("second").approved is None
    assert after.check_or_reserve_protected("done").approved is True


@pytest.mark.asyncio
async def test_gateway_reload_smaller_window_evicts_committed_for_new_key(tmp_path):
    path = str(tmp_path / "dedup.jsonl")
    before = IdempotencyStore(window_size=3, persist_enabled=True, persist_path=path)
    for key in ("old", "middle", "recent"):
        assert before.check_or_reserve_protected(key) is None
        if key != "recent":
            before.commit(key, True, "OK", 1)
    before.persist()

    after = IdempotencyStore(window_size=1, persist_enabled=True, persist_path=path)
    after.load()

    after.release("recent")
    policy = GatewayPolicy()
    policy._startup_holdoff_until = 0
    calls = []

    class Risk:
        def evaluate(self, intent):
            return SimpleNamespace(approved=True, intent=intent)

        def create_command(self, intent):
            return SimpleNamespace(cmd_id=2, intent=intent)

    class Adapter:
        async def execute(self, cmd):
            calls.append(cmd)
            return True

    service = GatewayService(
        channel=LocalIntentChannel(maxsize=4),
        risk_engine=Risk(),
        order_adapter=Adapter(),
        exposure_store=ExposureStore(),
        dedup_store=after,
        storm_guard=SimpleNamespace(state=StormGuardState.NORMAL),
        policy=policy,
    )
    service._metrics_enabled = False
    for key in ("old", "middle", "new"):
        intent = OrderIntent(
            intent_id=1,
            strategy_id="s",
            symbol="TX",
            intent_type=IntentType.NEW,
            side=Side.BUY,
            price=1_000_000,
            qty=1,
            tif=TIF.LIMIT,
            idempotency_key=key,
        )
        await service._process_envelope(IntentEnvelope(intent=intent, enqueued_ns=0, ack_token=key))
    assert len(calls) == 1
    assert calls[0].intent.idempotency_key == "new"
    assert after.size() == 1
    assert after.check_or_reserve_protected("new").approved is True
