"""Malformed numeric callbacks must follow the fill failure route."""

import asyncio
from unittest.mock import MagicMock

import pytest

from hft_platform.execution.normalizer import ExecutionNormalizer, RawExecEvent
from hft_platform.execution.router import ExecutionRouter


def test_order_negative_infinite_timestamp_retains_existing_fallback():
    raw = RawExecEvent(
        "order",
        {"order": {"ordno": "order", "quantity": 1}, "status": {"status": "Filled", "ts": float("-inf")}},
        1,
    )
    order = ExecutionNormalizer().normalize_order(raw)
    assert order is not None
    assert order.broker_ts_ns > 0


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["ts", "quantity"])
@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")])
async def test_router_nonfinite_fill_number_routes_to_wal(field, value, tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    data = {
        "ordno": "order",
        "code": "TEST",
        "action": "Buy",
        "price": 100,
        "quantity": 1,
        "account_id": "test",
        "custom_field": "strategy",
        "seqno": "fill",
        "ts": 1_700_000_000_000_000_000,
    }
    data[field] = value
    raw = RawExecEvent("deal", data, 1)

    class StopAfterOneQueue(asyncio.Queue):
        def task_done(self):
            super().task_done()
            router.running = False

    queue = StopAfterOneQueue()
    queue.put_nowait(raw)
    store = MagicMock()
    router = ExecutionRouter(MagicMock(), queue, {}, store, MagicMock())
    router._wal_fallback_write = MagicMock()
    assert ExecutionNormalizer().normalize_fill(raw) is None
    await router.run()
    router._wal_fallback_write.assert_called_once_with("deal_normalization_failed", data)
    store.on_fill.assert_not_called()
    store.on_fill_async.assert_not_called()
