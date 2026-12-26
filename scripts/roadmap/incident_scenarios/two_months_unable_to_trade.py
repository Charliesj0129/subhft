"""2026-08-08: post-connect hooks never run on a connect whose alias map stays empty.

The real MarketDataService._connect_sequence runs against a fake broker client whose
alias map is empty, as it is for a futures-only universe. A strategy binding is held
by a post-connect hook. The binding stays on the configured expiry unless the hook
runs.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import _rig

SRC = _rig.pin_tree()

from hft_platform.services.market_data import MarketDataService


class AliasFreeBrokerClient:
    """Stands in for the broker session, which is outside the process."""

    def __init__(self) -> None:
        self.alias_to_actual: dict[str, str] = {}
        self.on_alias_map_updated = None

    def login(self) -> bool:
        return True

    def validate_symbols(self) -> None:
        return None

    def fetch_snapshots(self) -> list:
        return []

    def subscribe_basket(self, callback) -> None:
        return None


async def run(inputs):
    chain = _rig.Chain()
    binding = {"symbol": inputs["configured_symbol"]}
    hooks_run = {"count": 0}

    def rebind_to_front_month() -> None:
        hooks_run["count"] += 1
        binding["symbol"] = inputs["front_month_symbol"]

    service = MarketDataService(
        bus=type("UnusedBus", (), {})(),
        raw_queue=asyncio.Queue(),
        client=AliasFreeBrokerClient(),
    )
    service._post_connect_hooks.append(rebind_to_front_month)
    await service._connect_sequence()
    chain.mark("post_connect_hooks_skipped", hooks_run["count"] == 0)
    chain.mark("strategy_bound_to_stale_symbol", binding["symbol"] != inputs["front_month_symbol"])
    end_state = {
        "strategy_symbol": binding["symbol"],
        "hooks_run": hooks_run["count"],
        "feed_state": getattr(service.state, "value", str(service.state)),
    }
    return chain, end_state


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    chain, end_state = asyncio.run(run(inputs))
    _rig.emit(SRC, chain, end_state)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
