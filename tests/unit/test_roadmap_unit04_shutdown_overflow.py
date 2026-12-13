"""Shutdown must process callbacks already held in the overflow buffer."""

import asyncio
from collections import deque
from unittest.mock import MagicMock, call, patch

import pytest

from hft_platform.execution.normalizer import RawExecEvent
from hft_platform.execution.router import ExecutionRouter


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [False, True])
async def test_shutdown_drains_overflow_in_fifo_order(queued, tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    queue = asyncio.Queue(maxsize=1)
    if queued:
        queue.put_nowait(RawExecEvent("deal", {"action": "invalid", "seqno": "queued"}, 1))
    overflow = deque(RawExecEvent("deal", {"action": "invalid", "seqno": seq}, 1) for seq in ("first", "second"))
    router = ExecutionRouter(MagicMock(), queue, {}, MagicMock(), MagicMock(), overflow_buf=overflow)
    router._wal_fallback_write = MagicMock()

    await router.stop()

    seqs = (["queued"] if queued else []) + ["first", "second"]
    assert router._wal_fallback_write.call_args_list == [
        call("deal_normalization_failed", {"action": "invalid", "seqno": seq}) for seq in seqs
    ]
    assert not overflow
    assert queue.empty()


@pytest.mark.asyncio
async def test_shutdown_deadline_reports_queued_and_overflow_callbacks(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    queue = asyncio.Queue()
    queue.put_nowait(RawExecEvent("deal", {}, 1))
    overflow = deque([RawExecEvent("deal", {}, 2)])
    router = ExecutionRouter(MagicMock(), queue, {}, MagicMock(), MagicMock(), overflow_buf=overflow)

    with patch("hft_platform.execution.router.logger") as logger:
        await router.stop(drain_timeout_s=0)

    logger.critical.assert_any_call("shutdown_drain_incomplete", queued=1, overflow=1)
    assert queue.qsize() == len(overflow) == 1
