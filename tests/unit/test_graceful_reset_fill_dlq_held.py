"""graceful_reset reports fills held for reconciliation apart from fills it drained."""

from unittest.mock import MagicMock, patch

import pytest

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import Side, StormGuardState
from hft_platform.execution.fill_dlq import OrphanedFillDLQ
from hft_platform.services.system import HFTSystem


def _fill(name: str) -> FillEvent:
    return FillEvent(
        fill_id=name,
        account_id="test",
        order_id=name,
        strategy_id="UNKNOWN",
        symbol="TEST",
        side=Side.BUY,
        qty=1,
        price=1_000_000,
        fee=0,
        tax=0,
        ingest_ts_ns=1,
        match_ts_ns=1,
    )


def _system_stub() -> MagicMock:
    system = MagicMock()
    system.checkpoint_writer = None
    system.position_store._recovery_positions = None
    system.storm_guard.state = StormGuardState.NORMAL
    system.platform_degrade_controller.reduce_only_active = False
    system.recon_service = None
    return system


@pytest.mark.asyncio
async def test_graceful_reset_reports_held_fills_apart_from_drained_and_keeps_them(tmp_path):
    dlq = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq"))
    dlq.hold_for_reconciliation(_fill("held"))
    dlq.add(_fill("ordinary"))

    with patch("hft_platform.execution.fill_dlq.get_orphaned_fill_dlq", return_value=dlq):
        results = await HFTSystem.graceful_reset(_system_stub(), reason="test_reset")

    assert results["fill_dlq"] == "drained 1 entries"
    assert results["fill_dlq_held"] == "1 held for reconciliation"
    assert dlq.count == 1
    assert dlq.pending_reconciliation_count == 1


@pytest.mark.asyncio
async def test_graceful_reset_reports_zero_held_when_nothing_is_held(tmp_path):
    dlq = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq"))
    dlq.add(_fill("ordinary"))

    with patch("hft_platform.execution.fill_dlq.get_orphaned_fill_dlq", return_value=dlq):
        results = await HFTSystem.graceful_reset(_system_stub(), reason="test_reset")

    assert results["fill_dlq"] == "drained 1 entries"
    assert results["fill_dlq_held"] == "0 held for reconciliation"
    assert dlq.count == 0
