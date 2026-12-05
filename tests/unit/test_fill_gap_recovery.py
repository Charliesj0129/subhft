"""Tests for G4: Cold-path fill gap recovery via ExecutionRouter.recover_fill_gaps().

Covers:
- DLQ orphaned fills remain unresolved when only a position checkpoint exists
- Dedup skip for fills already processed
- Empty DLQ short-circuits
- Unresolvable fills remain in DLQ
"""

import asyncio
import collections
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import Side
from hft_platform.execution.fill_dlq import get_orphaned_fill_dlq
from hft_platform.execution.positions import PositionStore
from hft_platform.execution.router import ExecutionRouter, fill_dedup_key


def _make_orphaned_fill(
    symbol: str = "TXFD6",
    order_id: str = "ORD1",
    fill_id: str = "FILL1",
) -> FillEvent:
    return FillEvent(
        fill_id=fill_id,
        account_id="ACC1",
        order_id=order_id,
        strategy_id="UNKNOWN",
        symbol=symbol,
        side=Side.BUY,
        qty=1,
        price=200000000,
        fee=0,
        tax=0,
        ingest_ts_ns=1000,
        match_ts_ns=2000,
    )


def _make_router(position_store: PositionStore | None = None) -> ExecutionRouter:
    bus = MagicMock()
    raw_queue = asyncio.Queue()
    order_id_map: dict[str, str] = {}
    store = position_store or PositionStore()
    terminal = MagicMock()
    router = ExecutionRouter(
        bus=bus,
        raw_queue=raw_queue,
        order_id_map=order_id_map,
        position_store=store,
        terminal_handler=terminal,
    )
    # Isolate from on-disk dedup state
    router._seen_fill_ids = collections.OrderedDict()
    return router


@pytest.fixture(autouse=True)
def _reset_dlq_singleton(tmp_path, monkeypatch):
    """Reset the DLQ singleton and use a temp path to avoid cross-test state."""
    import hft_platform.execution.fill_dlq as dlq_mod

    old = dlq_mod._dlq
    dlq_mod._dlq = None
    # Use temp path so tests don't load from or persist to the real .state/
    monkeypatch.setenv("HFT_FILL_DLQ_PERSIST_PATH", str(tmp_path / "test_dlq.jsonl"))
    yield
    dlq_mod._dlq = old


class TestRecoverFillGaps:
    @pytest.mark.asyncio
    async def test_empty_dlq_returns_zeros(self):
        router = _make_router()
        result = await router.recover_fill_gaps(checkpoint_path="/nonexistent")
        assert result == {"resolved": 0, "unresolved": 0, "skipped_dedup": 0}

    @pytest.mark.asyncio
    async def test_checkpoint_alone_does_not_prove_orphaned_fill_owner(self, tmp_path):
        """A checkpoint position is not evidence of an individual fill's owner."""
        # Prepare checkpoint with TXFD6 → strat_maker mapping
        from hft_platform.utils import jsonfast

        ckpt_data = {
            "trading_date": "20260414",
            "timestamp_ns": 0,
            "peak_equity_scaled": 0,
            "total_realized_pnl_scaled": 0,
            "positions": {
                "ACC1:strat_maker:TXFD6": {
                    "symbol": "TXFD6",
                    "net_qty": 1,
                    "avg_price_scaled": 200000000,
                    "realized_pnl_scaled": 0,
                    "fees_scaled": 0,
                },
            },
        }
        body = jsonfast.dumps_sorted(ckpt_data)
        import hashlib

        sha = hashlib.sha256(body).hexdigest()
        ckpt_data["sha256"] = sha
        ckpt_path = str(tmp_path / "checkpoint.json")
        with open(ckpt_path, "wb") as f:
            f.write(jsonfast.dumps_sorted(ckpt_data))

        # Seed DLQ with orphaned fill (unique fill_id to avoid dedup)
        dlq = get_orphaned_fill_dlq()
        orphan = _make_orphaned_fill(symbol="TXFD6", fill_id="G4_TEST_CKPT_1")
        dlq.add(orphan)
        assert dlq.count == 1

        # Router with empty order_id_map (simulating crash recovery)
        router = _make_router()
        result = await router.recover_fill_gaps(checkpoint_path=ckpt_path)

        assert result["resolved"] == 0
        assert result["unresolved"] == 1
        assert dlq.count == 1

    @pytest.mark.asyncio
    async def test_unresolvable_fills_remain_in_dlq(self):
        """Fills for unknown symbols stay in DLQ."""
        dlq = get_orphaned_fill_dlq()
        dlq.add(_make_orphaned_fill(symbol="UNKNOWN_SYM", fill_id="F_UNK"))
        assert dlq.count == 1

        router = _make_router()
        result = await router.recover_fill_gaps(checkpoint_path="/nonexistent")

        assert result["resolved"] == 0
        assert result["unresolved"] == 1
        assert dlq.count == 1  # Still in DLQ

    @pytest.mark.asyncio
    async def test_dedup_skips_already_processed_fills(self, tmp_path):
        """Fills whose dedup key is already in the dedup window are skipped."""
        import hashlib

        from hft_platform.utils import jsonfast

        ckpt_data = {
            "trading_date": "20260414",
            "timestamp_ns": 0,
            "peak_equity_scaled": 0,
            "total_realized_pnl_scaled": 0,
            "positions": {
                "ACC1:strat_a:TXFD6": {
                    "symbol": "TXFD6",
                    "net_qty": 1,
                    "avg_price_scaled": 200000000,
                    "realized_pnl_scaled": 0,
                    "fees_scaled": 0,
                },
            },
        }
        body = jsonfast.dumps_sorted(ckpt_data)
        sha = hashlib.sha256(body).hexdigest()
        ckpt_data["sha256"] = sha
        ckpt_path = str(tmp_path / "checkpoint.json")
        with open(ckpt_path, "wb") as f:
            f.write(jsonfast.dumps_sorted(ckpt_data))

        dlq = get_orphaned_fill_dlq()
        fill = _make_orphaned_fill(symbol="TXFD6", fill_id="ALREADY_SEEN")
        dlq.add(fill)

        router = _make_router()
        router._order_id_map["ORD1"] = "strat_a:1"
        # Pre-seed dedup window with the deal's key
        router._seen_fill_ids[fill_dedup_key(fill)] = None

        result = await router.recover_fill_gaps(checkpoint_path=ckpt_path)

        assert result["resolved"] == 0
        assert result["skipped_dedup"] == 1


@pytest.mark.parametrize("store", [SimpleNamespace(), SimpleNamespace(on_fill=None)], ids=["missing", "not_callable"])
@pytest.mark.asyncio
async def test_recover_fill_gaps_keeps_unapplied_fill_retryable_without_on_fill(store):
    dlq = get_orphaned_fill_dlq()
    fill = _make_orphaned_fill(fill_id="NO_FILL_HOOK")
    dlq.add(fill)
    router = _make_router()
    router.position_store = store
    router._order_id_map[fill.order_id] = "strat_a:1"

    result = await router.recover_fill_gaps()

    assert result == {"resolved": 0, "unresolved": 1, "skipped_dedup": 0}
    assert fill_dedup_key(fill) not in router._seen_fill_ids
    assert dlq.count == 1

    applied = []

    def on_fill(candidate):
        assert fill_dedup_key(candidate) not in router._seen_fill_ids
        applied.append(candidate)

    router.position_store = SimpleNamespace(on_fill=on_fill)
    result = await router.recover_fill_gaps()

    assert result == {"resolved": 1, "unresolved": 0, "skipped_dedup": 0}
    assert applied == [fill]
    assert fill_dedup_key(fill) in router._seen_fill_ids
    assert dlq.count == 0


def _batch_router(count: int):
    dlq = get_orphaned_fill_dlq()
    fills = [_make_orphaned_fill(fill_id=f"BATCH{i}", order_id=f"ORD{i}") for i in range(count)]
    router = _make_router()
    router.metrics = MagicMock()
    for fill in fills:
        dlq.add(fill)
        router._order_id_map[fill.order_id] = f"strat_a:{fill.order_id}"
    assert len({fill_dedup_key(fill) for fill in fills}) == count
    return router, dlq, fills


def _store_failing_on(fills, failing_index, error, mutate_before_raise=False):
    calls = []
    store = PositionStore()

    def on_fill(candidate):
        calls.append(candidate)
        if candidate is fills[failing_index] and not mutate_before_raise:
            raise error
        store.on_fill(candidate)
        if candidate is fills[failing_index]:
            raise error

    return SimpleNamespace(on_fill=on_fill, positions=store.positions), calls


@pytest.mark.parametrize("failing_index", [0, 1, 2], ids=["first", "middle", "last"])
@pytest.mark.parametrize("mutate_before_raise", [False, True], ids=["before_mutation", "after_mutation"])
@pytest.mark.asyncio
async def test_recover_fill_gaps_applies_the_rest_when_on_fill_raises_for_one_fill(failing_index, mutate_before_raise):
    router, dlq, fills = _batch_router(3)
    router.position_store, calls = _store_failing_on(
        fills, failing_index, RuntimeError("store down"), mutate_before_raise
    )

    result = await router.recover_fill_gaps()

    survivors = [fill for index, fill in enumerate(fills) if index != failing_index]
    assert result == {"resolved": 2, "unresolved": 1, "skipped_dedup": 0}
    assert calls == fills
    for fill in survivors:
        assert fill_dedup_key(fill) in router._seen_fill_ids
    assert fill_dedup_key(fills[failing_index]) not in router._seen_fill_ids
    assert dlq.count == 1
    assert dlq.pending_reconciliation_count == 1
    router.metrics.execution_router_errors_total.inc.assert_called_once_with()

    again = await router.recover_fill_gaps()

    assert again == {"resolved": 0, "unresolved": 1, "skipped_dedup": 0}
    assert calls == fills
    assert sum(pos.net_qty for pos in router.position_store.positions.values()) == 2 + int(mutate_before_raise)
    assert all(isinstance(pos.avg_price_scaled, int) for pos in router.position_store.positions.values())


@pytest.mark.parametrize("failing_index", [0, 1, 2], ids=["first", "middle", "last"])
@pytest.mark.parametrize("mutate_before_raise", [False, True], ids=["before_mutation", "after_mutation"])
@pytest.mark.asyncio
async def test_recover_fill_gaps_returns_unattempted_fills_to_the_dlq_when_cancelled(
    failing_index, mutate_before_raise
):
    router, dlq, fills = _batch_router(3)
    router.position_store, calls = _store_failing_on(
        fills, failing_index, asyncio.CancelledError(), mutate_before_raise
    )

    with pytest.raises(asyncio.CancelledError):
        await router.recover_fill_gaps()

    assert calls == fills[: failing_index + 1]
    for fill in fills[:failing_index]:
        assert fill_dedup_key(fill) in router._seen_fill_ids
    assert fill_dedup_key(fills[failing_index]) not in router._seen_fill_ids
    remaining = fills[failing_index + 1 :]
    assert dlq.count == len(remaining) + 1
    assert dlq.pending_reconciliation_count == 1
    assert sum(pos.net_qty for pos in router.position_store.positions.values()) == failing_index + int(
        mutate_before_raise
    )

    healthy = []
    router.position_store = SimpleNamespace(on_fill=healthy.append)
    result = await router.recover_fill_gaps()

    assert result == {"resolved": len(remaining), "unresolved": 1, "skipped_dedup": 0}
    assert healthy == remaining
    for fill in remaining:
        assert fill_dedup_key(fill) in router._seen_fill_ids
    assert dlq.count == 1
    assert dlq.pending_reconciliation_count == 1


@pytest.mark.parametrize("failing_index", [0, 1, 2], ids=["first", "middle", "last"])
@pytest.mark.asyncio
async def test_recover_fill_gaps_returns_unattempted_fills_when_error_reporting_raises(failing_index):
    router, dlq, fills = _batch_router(3)
    router.position_store, calls = _store_failing_on(fills, failing_index, RuntimeError("store down"))
    router.metrics.execution_router_errors_total.inc.side_effect = RuntimeError("metrics down")

    with pytest.raises(RuntimeError, match="metrics down"):
        await router.recover_fill_gaps()

    assert calls == fills[: failing_index + 1]
    assert fill_dedup_key(fills[failing_index]) not in router._seen_fill_ids
    remaining = fills[failing_index + 1 :]
    assert dlq.count == len(remaining) + 1
    assert dlq.pending_reconciliation_count == 1
    healthy = []
    router.position_store = SimpleNamespace(on_fill=healthy.append)

    result = await router.recover_fill_gaps()

    assert result == {"resolved": len(remaining), "unresolved": 1, "skipped_dedup": 0}
    assert healthy == remaining
    assert dlq.count == 1


@pytest.mark.asyncio
async def test_recover_fill_gaps_returns_the_whole_batch_when_on_fill_lookup_raises():
    router, dlq, fills = _batch_router(3)

    class UnavailableStore:
        @property
        def on_fill(self):
            raise RuntimeError("store unavailable")

    router.position_store = UnavailableStore()

    with pytest.raises(RuntimeError, match="store unavailable"):
        await router.recover_fill_gaps()

    assert dlq.count == len(fills)
    assert all(fill_dedup_key(fill) not in router._seen_fill_ids for fill in fills)
    healthy = []
    router.position_store = SimpleNamespace(on_fill=healthy.append)

    result = await router.recover_fill_gaps()

    assert result == {"resolved": 3, "unresolved": 0, "skipped_dedup": 0}
    assert healthy == fills
    assert dlq.count == 0
