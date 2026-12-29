"""Gateway exposure cannot bound a metadata-selected market order."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderCommand, OrderIntent, Side, StormGuardState
from hft_platform.core import timebase
from hft_platform.feed_adapter.shioaji.order_codec import ShioajiOrderCodec
from hft_platform.gateway.channel import IntentEnvelope, LocalIntentChannel
from hft_platform.gateway.dedup import IdempotencyStore
from hft_platform.gateway.exposure import ExposureKey, ExposureStore
from hft_platform.gateway.policy import GatewayPolicy
from hft_platform.gateway.service import GatewayService
from hft_platform.order.adapter import OrderAdapter


@pytest.fixture
def tmp_config(tmp_path):
    path = tmp_path / "order.yaml"
    path.write_text("rate_limits: {}\ncircuit_breaker: {}\n")
    return str(path)


@pytest.fixture(autouse=True)
def mock_adapter_dependencies(monkeypatch, tmp_path):
    monkeypatch.setenv("HFT_ORDER_ID_MAP_PERSIST_PATH", str(tmp_path / "order_ids.jsonl"))
    with (
        patch("hft_platform.order.adapter.MetricsRegistry") as metrics,
        patch("hft_platform.order.adapter.LatencyRecorder"),
        patch("hft_platform.order.adapter.SymbolMetadata") as metadata,
        patch("hft_platform.order.adapter.PriceCodec") as price_codec,
        patch("hft_platform.order.adapter.SymbolMetadataPriceScaleProvider"),
        patch("hft_platform.order.adapter.get_dlq"),
    ):
        metrics.get.return_value = MagicMock()
        metadata.return_value.order_params.return_value = {}
        metadata.return_value.exchange.return_value = "TAIFEX"
        metadata.return_value.product_type.return_value = "future"
        price_codec.return_value.descale.return_value = 500.0
        yield


@pytest.mark.asyncio
@pytest.mark.parametrize("price_type", ["MKT", "MKP"])
@pytest.mark.parametrize("via_gateway", [False, True])
async def test_gateway_metadata_market_order_is_not_dispatched(monkeypatch, tmp_config, price_type, via_gateway):
    monkeypatch.setenv("HFT_GATEWAY_ENABLED", "1")
    client = MagicMock()
    client.mode = "simulation"
    adapter = OrderAdapter(
        config_path=tmp_config, order_queue=asyncio.Queue(), broker_client=client, broker_codec=ShioajiOrderCodec()
    )
    adapter.shadow_sink.enabled = False
    adapter.metadata.order_params.return_value = {"price_type": price_type}
    adapter._call_api = AsyncMock(return_value=None)
    adapter._register_pending_fill = AsyncMock()
    adapter._send_dispatch_rejection = MagicMock()
    intent = OrderIntent(
        intent_id=1,
        strategy_id="s1",
        symbol="TMFK6",
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=22000_0000,
        qty=1,
        tif=TIF.IOC,
        price_type="LMT",
        idempotency_key="key1",
    )
    cmd = OrderCommand(
        cmd_id=1,
        intent=intent,
        deadline_ns=timebase.now_ns() + 10**10,
        storm_guard_state=StormGuardState.NORMAL,
        created_ns=timebase.now_ns(),
    )
    if via_gateway:

        class Risk:
            def evaluate(self, order):
                return SimpleNamespace(approved=True, intent=order)

            def create_command(self, order):
                return cmd

        policy = GatewayPolicy()
        policy._startup_holdoff_until = 0
        exposure = ExposureStore()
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
        await service._process_envelope(IntentEnvelope(intent=intent, enqueued_ns=0, ack_token="key1"))
        assert exposure.global_notional == 0
    else:
        assert await adapter._dispatch_to_api(cmd) is False
    adapter._call_api.assert_not_awaited()
    adapter.client.place_order.assert_not_called()
    adapter._send_dispatch_rejection.assert_called_once()
    assert adapter._send_dispatch_rejection.call_args.args[1] == "gateway_unbounded_market_order"
    assert "s1:1" not in adapter.live_orders


@pytest.mark.asyncio
@pytest.mark.parametrize("reuse_key", [False, True])
async def test_queued_market_rejection_releases_only_its_command_reservation(monkeypatch, tmp_config, reuse_key):
    monkeypatch.setenv("HFT_GATEWAY_ENABLED", "1")
    monkeypatch.setenv("HFT_PENDING_LEDGER", "off")
    client = MagicMock(mode="simulation")
    adapter = OrderAdapter(
        config_path=tmp_config, order_queue=asyncio.Queue(), broker_client=client, broker_codec=ShioajiOrderCodec()
    )
    adapter.shadow_sink.enabled = False
    adapter.running = True
    adapter.metadata.order_params.return_value = {"price_type": "MKT"}
    adapter._send_dispatch_rejection = MagicMock()
    intent = OrderIntent(
        intent_id=1,
        strategy_id="s1",
        symbol="TMFK6",
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=1_000_000,
        qty=1,
        tif=TIF.IOC,
        idempotency_key="key1",
    )
    cmd = OrderCommand(
        cmd_id=1,
        intent=intent,
        deadline_ns=timebase.now_ns() + 10**10,
        storm_guard_state=StormGuardState.NORMAL,
        created_ns=timebase.now_ns(),
    )

    class Risk:
        def evaluate(self, order):
            return SimpleNamespace(approved=True, intent=order)

        def create_command(self, order):
            return cmd

    policy = GatewayPolicy()
    policy._startup_holdoff_until = 0
    exposure = ExposureStore()
    dedup = IdempotencyStore(window_size=1, persist_enabled=False)
    service = GatewayService(
        channel=LocalIntentChannel(maxsize=2),
        risk_engine=Risk(),
        order_adapter=adapter,
        exposure_store=exposure,
        dedup_store=dedup,
        storm_guard=SimpleNamespace(state=StormGuardState.NORMAL),
        policy=policy,
    )
    service._metrics_enabled = False
    await service._process_envelope(IntentEnvelope(intent=intent, enqueued_ns=0, ack_token="key1"))
    assert exposure.global_notional == 1_000_000
    assert dedup.check_or_reserve_protected("key1").approved is None
    assert dedup.check_or_reserve_protected("new").reason_code == "DEDUP_CAPACITY"
    queued = adapter._api_queue.get_nowait()
    assert queued is cmd
    if reuse_key:
        exposure._order_ts["key1"] -= 100
        assert exposure.expire_stale_orders(30) == 1
    other_key = "key1" if reuse_key else "other"
    assert exposure.check_and_update_typed(
        ExposureKey("default", "s1", "TMFK6"),
        intent_type=int(IntentType.NEW),
        price=500_000,
        qty=1,
        order_key=other_key,
    ) == (True, "OK")
    assert await adapter._dispatch_to_api(queued) is False
    assert exposure.global_notional == 500_000
    assert exposure.has_order(other_key)
    assert exposure.release_by_command("key1", queued) == 0
    assert exposure.global_notional == 500_000
    adapter._send_dispatch_rejection.assert_called_once()
    client.place_order.assert_not_called()


@pytest.mark.asyncio
async def test_queued_gateway_order_becomes_evictable_after_worker_dispatch(monkeypatch, tmp_config):
    monkeypatch.setenv("HFT_GATEWAY_ENABLED", "1")
    adapter = OrderAdapter(
        config_path=tmp_config,
        order_queue=asyncio.Queue(),
        broker_client=MagicMock(mode="simulation"),
        broker_codec=ShioajiOrderCodec(),
    )
    adapter.shadow_sink.enabled = False
    adapter.running = True
    adapter._api_coalesce_window_s = 0
    intent = OrderIntent(
        intent_id=1,
        strategy_id="s1",
        symbol="TMFK6",
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=1_000_000,
        qty=1,
        tif=TIF.IOC,
        idempotency_key="key1",
    )
    cmd = OrderCommand(
        cmd_id=1,
        intent=intent,
        deadline_ns=timebase.now_ns() + 10**10,
        storm_guard_state=StormGuardState.NORMAL,
        created_ns=timebase.now_ns(),
    )

    class Risk:
        def evaluate(self, order):
            return SimpleNamespace(approved=True, intent=order)

        def create_command(self, order):
            return cmd

    policy = GatewayPolicy()
    policy._startup_holdoff_until = 0
    dedup = IdempotencyStore(window_size=1, persist_enabled=False)
    service = GatewayService(
        channel=LocalIntentChannel(maxsize=2),
        risk_engine=Risk(),
        order_adapter=adapter,
        exposure_store=ExposureStore(),
        dedup_store=dedup,
        storm_guard=SimpleNamespace(state=StormGuardState.NORMAL),
        policy=policy,
    )
    service._metrics_enabled = False
    await service._process_envelope(IntentEnvelope(intent=intent, enqueued_ns=0, ack_token="key1"))
    assert dedup.check_or_reserve_protected("key1").approved is None
    dispatched = asyncio.Event()

    async def send(command):
        assert command is cmd
        dispatched.set()
        return True

    adapter._dispatch_to_api = send
    worker = asyncio.create_task(adapter._api_worker())
    try:
        await asyncio.wait_for(dispatched.wait(), timeout=1)
        assert dedup.check_or_reserve_protected("key1").approved is True
        assert dedup.check_or_reserve_protected("new") is None
    finally:
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker
