"""2026-09-04: an order ACK in the nested broker shape was left unattributed.

The order topic carries action under `order` and the symbol under `contract`. The real
HFTSystem._on_exec, run unbound against a real OrderAdapter that has its pending fill
registered before dispatch, receives the ACK in that shape. The broker-id resolver is the
real one with an empty map, because the ACK lands before place_order returns the ids. A
missing `_resolved_strategy_id` is reported as the recorder's UNKNOWN label.
"""

from __future__ import annotations

import asyncio
import collections
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

import _rig

SRC = _rig.pin_tree()

import _order_rig as rig

from hft_platform.contracts.strategy import Side
from hft_platform.services.system import HFTSystem


def build_system(adapter):
    """A HFTSystem shell carrying only the fields _on_exec reads, as the unit tests build it."""
    system = HFTSystem.__new__(HFTSystem)
    system.order_adapter = adapter
    system.loop = None
    system.running = False
    system._exec_overflow_buf = collections.deque(maxlen=4096)
    system._EXEC_OVERFLOW_MAX = 4096
    system._exec_overflow_counter = 0
    system._exec_overflow_evicted = 0
    system.storm_guard = MagicMock()
    return system


def nested_order_ack(inputs):
    """The order-topic shape the broker sends: contract, order and status nested under payload."""
    return {
        "state": "Submitted",
        "payload": {
            "contract": {"code": inputs["symbol"]},
            "order": {"action": inputs["action"], "ordno": "B2", "seqno": "A1"},
            "status": {"status": "Submitted"},
        },
    }


async def run(inputs, directory):
    chain = _rig.Chain()
    adapter, _sink = rig.build_adapter(rig.order_config(directory, 5), lambda *args, **kwargs: None)
    order_key = f"{inputs['strategy_id']}:1"
    await adapter._register_pending_fill(order_key, inputs["symbol"], Side.BUY, inputs["pending_seq"])
    system = build_system(adapter)
    ack = nested_order_ack(inputs)
    system._on_exec("order", ack)
    strategy_id = ack.get("_resolved_strategy_id") or "UNKNOWN"
    client_order_id = ack.get("_resolved_order_key") or ""
    chain.mark("order_ack_left_unattributed", strategy_id != inputs["strategy_id"])
    return chain, {"strategy_id": strategy_id, "client_order_id": client_order_id}


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    with tempfile.TemporaryDirectory() as temp, rig.patched_infrastructure():
        chain, end_state = asyncio.run(run(inputs, Path(temp)))
    _rig.emit(SRC, chain, end_state)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
