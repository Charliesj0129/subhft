"""Expose aggregate reduce-only risk with two orders against one position."""

from __future__ import annotations

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side
from hft_platform.risk.storm_guard import StormGuard


def main() -> None:
    guard = StormGuard(position_provider=lambda _symbol, _strategy: 1)
    guard.trigger_halt("unit08 aggregate exposure probe")
    approvals = 0
    for intent_id in (1, 2):
        intent = OrderIntent(intent_id, "s", "X", IntentType.NEW, Side.SELL, 10000, 1)
        approvals += int(guard.validate(intent)[0])

    position_after_all_fills = 1 - approvals
    print(f"orders=2 approved={approvals} initial_position=1 position_after_all_fills={position_after_all_fills}")
    if position_after_all_fills < 0:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
