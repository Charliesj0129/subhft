"""2026-09-08: a healthy reconnect is reported as failed because the wrapper expires first.

The real MarketDataService._trigger_reconnect wraps the broker client's reconnect in a
wait_for backstop. The fake broker client returns True after the recorded logout-stage
duration. The backstop is the shipped MarketDataService default, read from the tree
under test.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import _rig

SRC = _rig.pin_tree()

from hft_platform.services.market_data import MarketDataService


class SlowBrokerClient:
    """Stands in for the broker SDK session, which is outside the process."""

    def __init__(self, duration_s: float) -> None:
        self.duration_s = duration_s
        self.result = None
        self.done = threading.Event()

    def reconnect(self, reason: str, force_login: bool) -> bool:
        time.sleep(self.duration_s)
        self.result = True
        self.done.set()
        return True


async def run(inputs):
    chain = _rig.Chain()
    client = SlowBrokerClient(inputs["reconnect_duration_s"])
    service = MarketDataService(
        bus=SimpleNamespace(),
        raw_queue=asyncio.Queue(),
        client=client,
    )
    result = await service._trigger_reconnect(inputs["gap_s"], reason=inputs["reason"])
    finished_at_return = client.done.is_set()
    feed_state = service.state
    state_name = getattr(feed_state, "value", str(feed_state))
    await asyncio.to_thread(client.done.wait)
    chain.mark("wrapper_timeout_fired_first", (not result) and not finished_at_return)
    chain.mark("healthy_reconnect_reported_failed", (not result) and client.result is True)
    end_state = {"trigger_result": bool(result), "feed_state": state_name, "client_reconnect_ok": client.result is True}
    return chain, end_state


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    chain, end_state = asyncio.run(run(inputs))
    _rig.emit(SRC, chain, end_state)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
