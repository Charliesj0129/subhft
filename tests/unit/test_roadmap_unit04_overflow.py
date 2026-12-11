"""Execution overflow must keep every callback that cannot enter the queue."""

import asyncio
from collections import deque
from unittest.mock import MagicMock

import pytest

from hft_platform.execution.normalizer import RawExecEvent
from hft_platform.execution.router import ExecutionRouter


@pytest.mark.asyncio
async def test_router_overflow_queue_full_retains_unqueued_callbacks(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))

    class StopAfterOneQueue(asyncio.Queue):
        def task_done(self):
            super().task_done()
            router.running = False

    queue = StopAfterOneQueue(maxsize=1)
    trigger = RawExecEvent("unrecognized", {}, 0)
    items = [RawExecEvent("deal", {"id": index}, 0) for index in range(3)]
    overflow = deque(items)
    queue.put_nowait(trigger)
    router = ExecutionRouter(MagicMock(), queue, {}, MagicMock(), MagicMock(), overflow_buf=overflow)

    await router.run()

    assert queue.get_nowait() is items[0]
    assert list(overflow) == items[1:]
