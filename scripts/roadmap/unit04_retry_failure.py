#!/usr/bin/env python3
"""Probe whether a failed position update retains its resolved orphan fill."""

import asyncio
import os
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import Side
from hft_platform.execution.fill_dlq import OrphanedFillDLQ
from hft_platform.execution.router import ExecutionRouter


async def probe(path: Path) -> None:
    os.environ["HFT_FILL_DEDUP_PERSIST_PATH"] = str(path / "dedup")
    dlq = OrphanedFillDLQ(persist_path=str(path / "dlq"))
    dlq.add(
        FillEvent(
            fill_id="synthetic-fill",
            account_id="synthetic-account",
            order_id="synthetic-order",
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
    )
    store = MagicMock()
    store.on_fill_async = AsyncMock(side_effect=RuntimeError("injected position failure"))
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {}, store, MagicMock())
    with (
        patch("hft_platform.execution.fill_dlq.get_orphaned_fill_dlq", return_value=dlq),
        patch.object(router.normalizer, "_resolve_strategy_id", return_value="synthetic-strategy"),
    ):
        try:
            await router._retry_orphaned_fills()
        except RuntimeError as exc:
            if str(exc) != "injected position failure":
                raise
        else:
            raise RuntimeError("expected injected failure did not occur")
    print(f"initial_orphans=1 retained_after_position_failure={dlq.count}")
    if dlq.count != 1:
        raise SystemExit(1)


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="unit04-retry-") as tmp:
        asyncio.run(probe(Path(tmp)))


if __name__ == "__main__":
    main()
