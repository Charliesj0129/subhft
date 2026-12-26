"""2026-09-08: quote_pool_degraded fired CRITICAL at every TAIFEX close.

Four connection slots go DEGRADED at the 13:45 CST close with no ticks. The real
QuoteConnectionPool.update_metrics is driven across two ticks more than the
300s alert window apart, with the broker feed silence and the clock as the only
replaced parts. The real session gate and the real debounce decide the outcome.
"""

from __future__ import annotations

import datetime as dt
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

import _rig

SRC = _rig.pin_tree()

import yaml

from hft_platform.core import timebase
from hft_platform.feed_adapter.shioaji import quote_connection_pool as qcp
from hft_platform.feed_adapter.shioaji.facade_slot import FacadeSlot, FacadeState


def to_epoch(text):
    return dt.datetime.fromisoformat(text).timestamp()


def build_pool(directory, slot_states):
    symbols = [{"code": f"SYM{group}", "exchange": "TSE", "group": group} for group in range(len(slot_states))]
    symbols_path = directory / "symbols.yaml"
    symbols_path.write_text(yaml.safe_dump({"symbols": symbols}))
    pool = qcp.QuoteConnectionPool(str(symbols_path), {}, num_conns=len(slot_states))
    pool._slots = []
    pool._clients = []
    for index, name in enumerate(slot_states):
        facade = mock.MagicMock()
        facade.logged_in = True
        facade.subscribed_count = 0
        slot = FacadeSlot(conn_id=str(index), facade=facade)
        slot.state = FacadeState[name]
        pool._slots.append(slot)
        pool._clients.append(facade)
    return pool


def alerts_during_session(inputs, directory):
    """Control: the same silence while the day session is open must still raise the alert."""
    pool = build_pool(directory, inputs["slot_states"])
    logger = mock.MagicMock()
    clock = {"epoch": 0.0}
    with ExitStack() as stack:
        stack.enter_context(mock.patch.object(qcp, "logger", logger))
        stack.enter_context(mock.patch.object(timebase, "now_s", side_effect=lambda: clock["epoch"]))
        stack.enter_context(mock.patch.object(qcp.time, "monotonic", side_effect=lambda: clock["epoch"]))
        for text in inputs["control_ticks_utc"]:
            clock["epoch"] = to_epoch(text)
            pool.update_metrics()
    return any(call.args and call.args[0] == "quote_pool_degraded" for call in logger.critical.call_args_list)


def run(inputs, directory):
    chain = _rig.Chain()
    control = alerts_during_session(inputs, directory)
    pool = build_pool(directory, inputs["slot_states"])
    logger = mock.MagicMock()
    clock = {"epoch": 0.0}
    ticks = [to_epoch(text) for text in inputs["silence_ticks_utc"]]
    with ExitStack() as stack:
        stack.enter_context(mock.patch.object(qcp, "logger", logger))
        stack.enter_context(mock.patch.object(timebase, "now_s", side_effect=lambda: clock["epoch"]))
        stack.enter_context(mock.patch.object(qcp.time, "monotonic", side_effect=lambda: clock["epoch"]))
        clock["epoch"] = ticks[0]
        session_open_at_first_tick = bool(pool.session_open_now())
        all_degraded = all(slot.state == FacadeState.DEGRADED for slot in pool._slots)
        timer_started = False
        for epoch in ticks:
            clock["epoch"] = epoch
            pool.update_metrics()
            timer_started = timer_started or pool._pool_degraded_since_mono != 0.0
    critical_calls = [
        call for call in logger.critical.call_args_list if call.args and call.args[0] == "quote_pool_degraded"
    ]
    chain.mark("feed_silent_at_close_all_slots_degraded", all_degraded and not session_open_at_first_tick)
    chain.mark("silence_read_as_pool_outage", timer_started)
    chain.mark("critical_quote_pool_degraded_fired", len(critical_calls) > 0)
    return chain, {
        "critical_fired": len(critical_calls) > 0,
        "pool_degraded_alerted": bool(pool._pool_degraded_alerted),
        "in_session_outage_alerts": control,
    }


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    with tempfile.TemporaryDirectory() as temp:
        chain, end_state = run(inputs, Path(temp))
    _rig.emit(SRC, chain, end_state)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
