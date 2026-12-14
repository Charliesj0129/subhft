"""Unrecognized execution sides must not silently become buys."""

import asyncio
from unittest.mock import MagicMock

import pytest

from hft_platform.contracts.strategy import Side
from hft_platform.execution.normalizer import ExecutionNormalizer, RawExecEvent
from hft_platform.execution.router import ExecutionRouter


@pytest.mark.parametrize("action", [None, "", "unknown", "resell"])
def test_fill_side_unrecognized_action_is_rejected(action):
    data = {
        "ordno": "order",
        "code": "TEST",
        "action": action,
        "price": 100,
        "quantity": 1,
        "account_id": "test",
        "custom_field": "strategy",
        "seqno": "fill",
        "ts": 1_700_000_000_000_000_000,
    }
    assert ExecutionNormalizer().normalize_fill(RawExecEvent("deal", data, 1)) is None


@pytest.mark.parametrize(
    ("action", "side"),
    [("Buy", Side.BUY), ("Action.Sell", Side.SELL), (-1, Side.SELL), (Side.BUY, Side.BUY), (Side.SELL, Side.SELL)],
)
def test_fill_side_known_action_is_preserved(action, side):
    data = {
        "ordno": "order",
        "code": "TEST",
        "action": action,
        "price": 100,
        "quantity": 1,
        "account_id": "test",
        "custom_field": "strategy",
        "seqno": "fill",
        "ts": 1_700_000_000_000_000_000,
    }
    fill = ExecutionNormalizer().normalize_fill(RawExecEvent("deal", data, 1))
    assert fill is not None
    assert fill.side == side


@pytest.mark.asyncio
async def test_router_unrecognized_fill_side_routes_raw_to_wal(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))

    class StopAfterOneQueue(asyncio.Queue):
        def task_done(self):
            super().task_done()
            router.running = False

    queue = StopAfterOneQueue()
    data = {"action": "unknown", "price": 100, "quantity": 1, "account_id": "test"}
    queue.put_nowait(RawExecEvent("deal", data, 1))
    store = MagicMock()
    router = ExecutionRouter(MagicMock(), queue, {}, store, MagicMock())
    router._wal_fallback_write = MagicMock()

    await router.run()

    router._wal_fallback_write.assert_called_once_with("deal_normalization_failed", data)
    store.on_fill.assert_not_called()
    store.on_fill_async.assert_not_called()


@pytest.mark.asyncio
async def test_shutdown_unrecognized_fill_side_routes_raw_to_wal(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    queue = asyncio.Queue()
    data = {"action": "unknown", "price": 100, "quantity": 1, "account_id": "test"}
    queue.put_nowait(RawExecEvent("deal", data, 1))
    store = MagicMock()
    router = ExecutionRouter(MagicMock(), queue, {}, store, MagicMock())
    router._wal_fallback_write = MagicMock()

    await router.stop()

    router._wal_fallback_write.assert_called_once_with("deal_normalization_failed", data)
    store.on_fill.assert_not_called()
