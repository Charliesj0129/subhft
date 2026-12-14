"""Check durable fill DLQ snapshots after abrupt writer exit, using synthetic events only."""

import argparse
import os
import sys
import tempfile
from pathlib import Path

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import Side
from hft_platform.execution.fill_dlq import OrphanedFillDLQ


def event(seq: int) -> FillEvent:
    return FillEvent(
        fill_id=f"fill-{seq}",
        account_id="synthetic",
        order_id=f"order-{seq}",
        strategy_id="UNKNOWN",
        symbol="TEST",
        side=Side.BUY if seq % 2 else Side.SELL,
        qty=1 + seq % 7,
        price=1_000_000 + seq,
        fee=200,
        tax=100,
        ingest_ts_ns=1_800_000_000_000_000_001 + seq,
        match_ts_ns=1_800_000_000_000_000_000 + seq,
        decision_price=999_900,
        arrival_price=999_950,
        client_order_id=f"test:{seq}",
        trace_id=f"trace-{seq}",
    )


def trial(path: Path, seq: int) -> bool:
    ordinary, uncertain = event(seq * 2 + seq % 2), event(seq * 2 + 1 - seq % 2)
    pid = os.fork()
    if pid == 0:
        try:
            writer = OrphanedFillDLQ(persist_path=str(path))
            writer.add(ordinary)
            writer.hold_for_reconciliation(uncertain)
            if writer.persist() == (2, 0):
                os._exit(21)  # No shutdown, Python cleanup or flush on exit.
        finally:
            os._exit(22)
    _, status = os.waitpid(pid, 0)
    if os.waitstatus_to_exitcode(status) != 21:
        return False
    reader = OrphanedFillDLQ(persist_path=str(path))
    return (
        reader.load() == (2, 0)
        and reader.drain() == [ordinary]
        and reader.drain() == []
        and reader.count == reader.pending_reconciliation_count == 1
        and list(reader._pending_reconciliation.values()) == [uncertain]
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=int, default=1000)
    parser.add_argument("--directory", default=tempfile.gettempdir())
    args = parser.parse_args()
    if args.cases < 1:
        parser.error("--cases must be positive")
    with tempfile.TemporaryDirectory(dir=args.directory) as root:
        for i in range(args.cases):
            if not trial(Path(root) / "fills", i):
                sys.stderr.write(f"DLQ recovery mismatch at case {i + 1}\n")
                return 1
    sys.stdout.write(f"cases={args.cases} recovered={2 * args.cases} held={args.cases} mismatches=0\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
