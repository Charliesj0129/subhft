"""A persisted unresolved fill can be retried after a restart."""

import asyncio
from unittest.mock import MagicMock, patch

import pytest

from hft_platform.execution.fill_dlq import OrphanedFillDLQ
from hft_platform.execution.positions import PositionStore
from hft_platform.execution.router import ExecutionRouter
from tests.unit.test_roadmap_unit04_retry_safety import _fill


@pytest.mark.asyncio
async def test_normal_shutdown_unresolved_fill_retries_after_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    dlq = OrphanedFillDLQ(max_size=1, persist_path=str(tmp_path / "fills"))
    dlq.add(_fill("overflow"))
    assert dlq.persist() == (1, 0)
    recovered = OrphanedFillDLQ(max_size=1, persist_path=str(tmp_path / "fills"))
    assert recovered.load() == (1, 0)
    store = PositionStore()
    store.load_recovery("test", "TEST", 0, 1_000_000, strategy_id="strategy")
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {}, store, MagicMock())
    with (
        patch("hft_platform.execution.fill_dlq.get_orphaned_fill_dlq", return_value=recovered),
        patch.object(router.normalizer, "_resolve_strategy_id", return_value="strategy"),
    ):
        await router._retry_orphaned_fills()
    assert store.net_qty_for_symbol("TEST", "strategy") == 1
    assert recovered.count == 0
