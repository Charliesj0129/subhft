"""2026-09-08: the order session stayed down for 45 hours with nothing re-authenticating it.

The order path has its own broker session. Orders keep failing with SessionNotEstablished on
that session. The real OrderAdapter sends them and counts the orders it gives up on; the real
HFTSystem._check_order_session_once is the watchdog decision. The broker session, its login
and the order-session startup callbacks are the fake, standing in for what is outside the
process. Before the fix there is no watchdog, so the decision is never made; the scenario
reports that as no recovery attempt rather than assuming one.
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import _rig

SRC = _rig.pin_tree()

import _order_rig as rig

from hft_platform.contracts.strategy import IntentType, Side
from hft_platform.services.system import HFTSystem


class FakeOrderSession:
    """The broker's order session: refuses placements until a login succeeds, as the SDK does during an outage."""

    def __init__(self, broker_error, relogin_succeeds):
        self.broker_error = broker_error
        self.relogin_succeeds = relogin_succeeds
        self.logged_in = True
        self.placed = 0
        self.refused = 0
        self.reconnect_calls = []
        self.callback_sets = []

    def place_order(self, *args, **kwargs):
        if not self.logged_in:
            self.refused += 1
            raise RuntimeError(self.broker_error)
        self.placed += 1
        return MagicMock()

    def reconnect(self, reason, force=False):
        self.reconnect_calls.append((reason, force))
        if self.relogin_succeeds:
            self.logged_in = True
        return self.relogin_succeeds

    def set_execution_callbacks(self, on_order, on_deal):
        self.callback_sets.append((on_order, on_deal))


def build_system(adapter, session):
    """A HFTSystem shell with the order client and the execution callbacks run() leaves behind at startup."""
    system = HFTSystem.__new__(HFTSystem)
    system.order_adapter = adapter
    system.order_client = session
    system.running = True

    def on_order(state, payload):
        system._on_exec("order", {"state": state, "payload": payload})

    def on_deal(payload):
        system._on_exec("deal", {"payload": payload})

    system._exec_callbacks = (on_order, on_deal)
    session.set_execution_callbacks(on_order=on_order, on_deal=on_deal)
    return system


def new_order(source, inputs):
    return source.factory(
        strategy_id=inputs["strategy_id"],
        symbol=inputs["symbol"],
        price=inputs["price"],
        qty=1,
        side=Side.BUY,
        intent_type=IntentType.NEW,
        tif="ROD",
    )


async def run(inputs, directory):
    chain = _rig.Chain()
    session = FakeOrderSession(inputs["broker_error"], inputs["relogin_succeeds"])
    adapter, _sink = rig.build_adapter(rig.order_config(directory, inputs["breaker_threshold"]), session.place_order)
    system = build_system(adapter, session)
    session.logged_in = False
    session.callback_sets.clear()
    source = rig.IntentSource()
    for _ in range(inputs["dead_orders"]):
        await adapter.execute(rig.command(new_order(source, inputs)))
    rig.drain(_sink)
    chain.mark("orders_lost_to_unestablished_session", session.placed == 0 and session.refused >= inputs["dead_orders"])
    check = getattr(system, "_check_order_session_once", None)
    if check is not None:
        with patch("hft_platform.observability.metrics.MetricsRegistry.get", return_value=MagicMock()):
            await check(inputs["watchdog_threshold"])
    chain.mark("no_session_recovery_attempted", not session.reconnect_calls)
    await adapter.execute(rig.command(new_order(source, inputs)))
    placed_after_recovery = session.placed > 0
    end_state = {
        "session_up": session.logged_in,
        "execution_callbacks_restored": len(session.callback_sets) > 0,
        "order_placed_after_recovery": placed_after_recovery,
    }
    return chain, end_state


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    with tempfile.TemporaryDirectory() as temp, rig.patched_infrastructure():
        chain, end_state = asyncio.run(run(inputs, Path(temp)))
    _rig.emit(SRC, chain, end_state)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
