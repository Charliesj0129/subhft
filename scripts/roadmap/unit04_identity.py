#!/usr/bin/env python3
"""Check whether otherwise identical fills in different accounts collide."""

from dataclasses import replace

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import Side
from hft_platform.execution.router import fill_dedup_key


def main() -> None:
    first = FillEvent(
        fill_id="synthetic-fill",
        account_id="synthetic-account-a",
        order_id="synthetic-order",
        strategy_id="synthetic-strategy",
        symbol="TEST",
        side=Side.BUY,
        qty=1,
        price=1_000_000,
        fee=0,
        tax=0,
        ingest_ts_ns=1,
        match_ts_ns=1,
    )
    second = replace(first, account_id="synthetic-account-b")
    collisions = int(fill_dedup_key(first) == fill_dedup_key(second))
    print(f"distinct_fills=2 collisions={collisions}")
    if collisions:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
