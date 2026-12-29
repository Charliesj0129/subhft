"""The default assembled risk service must account for outstanding orders."""

import asyncio
from contextlib import ExitStack
from unittest.mock import patch

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.execution.positions import PositionStore
from hft_platform.risk.engine import RiskEngine
from hft_platform.risk.storm_guard import StormGuard
from hft_platform.services.bootstrap import SystemBootstrapper


@pytest.mark.asyncio
async def test_default_assembly_rejects_second_unfilled_buy(tmp_path, monkeypatch):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    monkeypatch.setenv("HFT_MODE", "sim")
    monkeypatch.setenv("HFT_PENDING_LEDGER", "enforce")
    monkeypatch.delenv("HFT_TRADING_ACCOUNTS", raising=False)
    monkeypatch.delenv("HFT_GATEWAY_ENABLED", raising=False)
    monkeypatch.setenv("HFT_FEATURE_ENGINE_ENABLED", "0")
    names = (
        "MarketDataService",
        "OrderAdapter",
        "ExecutionGateway",
        "ExecutionRouter",
        "ReconciliationService",
        "StrategyRunner",
        "RecorderService",
        "RingBufferBus",
        "SymbolMetadata",
        "SymbolMetadataPriceScaleProvider",
        "LatencyRecorder",
        "FeatureEngine",
    )
    with ExitStack() as stack:
        facade = stack.enter_context(patch("hft_platform.feed_adapter.shioaji.facade.ShioajiClientFacade"))
        facade.return_value.get_default_account_id.return_value = "acct"
        stack.enter_context(patch("hft_platform.feed_adapter.shioaji.quote_connection_pool.QuoteConnectionPool"))
        mocks = {name: stack.enter_context(patch(f"hft_platform.services.bootstrap.{name}")) for name in names}
        mocks["MarketDataService"].return_value.committed_view = None
        mocks["SymbolMetadataPriceScaleProvider"].return_value.scale_factor.return_value = 10000
        mocks["SymbolMetadataPriceScaleProvider"].return_value.metadata = mocks["SymbolMetadata"].return_value
        mocks["SymbolMetadata"].return_value.contract_multiplier.return_value = 1
        mocks["SymbolMetadata"].return_value.product_type.return_value = "future"
        stack.enter_context(patch("hft_platform.services.bootstrap.RiskEngine", RiskEngine))
        stack.enter_context(patch("hft_platform.services.bootstrap.PositionStore", PositionStore))
        stack.enter_context(patch("hft_platform.services.bootstrap.StormGuard", StormGuard))
        bootstrapper = SystemBootstrapper({"paths": {"strategy_limits": str(config)}})
        stack.enter_context(patch.object(bootstrapper, "_check_session_ownership", return_value=False))
        registry = bootstrapper.build()
    for coroutine in registry.deferred_tasks:
        coroutine.close()
    assert registry.gateway_service is None
    first = OrderIntent(1, "s", "TEST", IntentType.NEW, Side.BUY, 1000, 1, TIF.LIMIT)
    second = OrderIntent(2, "s", "TEST", IntentType.NEW, Side.BUY, 1000, 1, TIF.LIMIT)
    registry.risk_queue.put_nowait(first)
    registry.risk_queue.put_nowait(second)
    # This test runs the engine without HFTSystem.run, so own the same journal lifecycle here.
    monkeypatch.chdir(tmp_path)
    journal = registry.risk_engine.admission.durable_journal
    assert journal is not None
    await journal.start()
    task = asyncio.create_task(registry.risk_engine.run())
    try:
        await asyncio.wait_for(registry.risk_queue.join(), timeout=5)
    finally:
        task.cancel()
        try:
            await task
        finally:
            await asyncio.to_thread(journal.close)
    assert len(list((tmp_path / "exec_state").glob("pending-ledger-*.journal"))) == 1
    assert registry.order_queue.qsize() == 1
    assert registry.order_queue.get_nowait().intent.intent_id == first.intent_id
