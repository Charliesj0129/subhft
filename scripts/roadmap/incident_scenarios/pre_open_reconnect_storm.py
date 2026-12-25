"""2026-08-07: feed-gap reconnects fired inside the night pre-open lead.

Four pooled facades carry no market data while the 14:45 Taipei pre-open lead is open but the
night session is still shut. The real QuoteConnectionPool health check drives each slot through
CONNECTED to DEGRADED and then decides whether to schedule a reconnect. Only the broker-side
reconnect worker is replaced by a recorder; the health FSM and the gate under test are the
production code of whichever tree is imported.
"""

from __future__ import annotations

import datetime as dt
import os
import sys
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import _rig

SRC = _rig.pin_tree()

from hft_platform.core.market_calendar import get_calendar
from hft_platform.feed_adapter.shioaji.facade_slot import FacadeSlot, FacadeState
from hft_platform.feed_adapter.shioaji.quote_connection_pool import QuoteConnectionPool

MONOTONIC_START = 1000.0


def run(inputs):
    zone = ZoneInfo(inputs["timezone"])
    gate_open = dt.datetime.fromisoformat(inputs["gate_opens_local"]).replace(tzinfo=zone)
    clock = {"elapsed": 0}
    calendar = get_calendar()

    def wall_now():
        return gate_open.timestamp() + clock["elapsed"]

    def session_is_open():
        moment = dt.datetime.fromtimestamp(wall_now(), tz=zone)
        return bool(calendar.is_trading_hours(moment, product_type="future"))

    def mono_now():
        return MONOTONIC_START + clock["elapsed"]

    scheduled = []
    degraded_before_open = set()

    def record_schedule(_pool, conn_id):
        scheduled.append({"conn_id": conn_id, "session_open": session_is_open()})

    sym_path = Path(os.getcwd()) / "symbols.yaml"
    sym_path.write_text("symbols: []\n", encoding="utf-8")

    with (
        patch("time.monotonic", side_effect=mono_now),
        patch("hft_platform.core.timebase.now_s", side_effect=wall_now),
        patch.object(QuoteConnectionPool, "_schedule_reconnect", record_schedule),
    ):
        pool = QuoteConnectionPool(str(sym_path), {}, num_conns=inputs["facades"])
        slots = []
        for index in range(inputs["facades"]):
            slot = FacadeSlot(conn_id=f"conn-{index}", facade=None)
            slot.state = FacadeState.CONNECTED
            slots.append(slot)
        pool._slots = slots
        before_open = range(inputs["timeline_seconds"] + 1)
        in_session = range(inputs["control_after_seconds"], inputs["control_after_seconds"] + 30)
        for elapsed in [*before_open, *in_session]:
            clock["elapsed"] = elapsed
            pool.check_facade_health()
            if not session_is_open():
                for slot in slots:
                    if slot.state is FacadeState.DEGRADED:
                        degraded_before_open.add(slot.conn_id)

    scheduled_before_open = {item["conn_id"] for item in scheduled if not item["session_open"]}
    scheduled_in_session = {item["conn_id"] for item in scheduled if item["session_open"]}
    chain = _rig.Chain()
    chain.mark("feed_gap_during_pre_open_lead_degrades_slot", bool(degraded_before_open))
    chain.mark("feed_gap_triggers_reconnect_before_open", bool(scheduled_before_open))
    return chain, {
        "facades_scheduled_before_open": len(scheduled_before_open),
        "facades_scheduled_in_session": len(scheduled_in_session),
    }


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    chain, end_state = run(inputs)
    _rig.emit(SRC, chain, end_state)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
