"""Orphaned fills still waiting for an owner are visible, also after a restart.

``orphaned_fill_total`` counts arrivals, so three fills of 2026-12-21 sat in the queue for eleven days with no alert:
the counter starts at 0 again with the process, and nothing exported how many were still there.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import Side
from hft_platform.execution import fill_dlq
from hft_platform.execution import router as router_module
from hft_platform.execution.fill_dlq import OrphanedFillDLQ
from hft_platform.observability.metrics import MetricsRegistry


def _fill(number: int) -> FillEvent:
    return FillEvent(
        fill_id=f"F{number}",
        account_id="TEST",
        order_id=f"O{number}",
        strategy_id="UNKNOWN",
        symbol="TMFA7",
        side=Side.BUY,
        qty=1,
        price=450_000_000,
        fee=0,
        tax=0,
        ingest_ts_ns=number,
        match_ts_ns=number,
    )


def _saved_queue(path: Path, count: int) -> None:
    queue = OrphanedFillDLQ(persist_path=str(path))
    for number in range(1, count + 1):
        queue.add(_fill(number))
    assert queue.persist() == (count, 0)


@pytest.fixture
def restarted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A process that has not touched the queue yet, as after a restart."""
    path = tmp_path / "fill_dlq.jsonl"
    monkeypatch.setenv("HFT_FILL_DLQ_PERSIST_PATH", str(path))
    monkeypatch.setattr(fill_dlq, "_dlq", None)
    return path


async def _one_tick(monkeypatch: pytest.MonkeyPatch) -> float:
    router: Any = object.__new__(router_module.ExecutionRouter)
    router.running = True
    router._dlq_retry_tick_pending = False
    router.metrics = MetricsRegistry.get()
    router.raw_queue = SimpleNamespace(put_nowait=lambda _tick: setattr(router, "running", False))
    slept: list[float] = []

    async def sleep(delay: float) -> None:
        slept.append(delay)
        if len(slept) == 2:
            router.running = False

    monkeypatch.setattr(router_module.asyncio, "sleep", sleep)
    await router._periodic_dlq_retry_ticks()
    return MetricsRegistry.get().orphaned_fills_pending.collect()[0].samples[0].value


@pytest.mark.asyncio
async def test_fills_left_by_the_last_run_are_counted_after_a_restart(restarted: Path, monkeypatch) -> None:
    _saved_queue(restarted, 3)
    assert await _one_tick(monkeypatch) == 3


@pytest.mark.asyncio
async def test_nothing_waiting_is_zero(restarted: Path, monkeypatch) -> None:
    MetricsRegistry.get().orphaned_fills_pending.set(3)
    assert await _one_tick(monkeypatch) == 0


@pytest.mark.asyncio
async def test_a_row_that_cannot_be_read_still_counts(restarted: Path, monkeypatch) -> None:
    _saved_queue(restarted, 1)
    with restarted.open("a") as saved:
        saved.write("not json\n")
    assert await _one_tick(monkeypatch) == 2


def test_a_queue_that_could_not_be_opened_is_not_empty(tmp_path: Path) -> None:
    queue = OrphanedFillDLQ(persist_path=str(tmp_path))
    queue.load()
    assert queue.unresolved_count == 1


def test_fills_pushed_out_of_a_full_queue_still_count(tmp_path: Path) -> None:
    queue = OrphanedFillDLQ(max_size=2, persist_path=str(tmp_path / "fill_dlq.jsonl"))
    for number in range(1, 4):
        queue.add(_fill(number))
    assert (queue.count, queue.unresolved_count) == (2, 3)
