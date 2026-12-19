"""2026-09-07: a breaker-open rejection never gives the maker its pending slot back.

Five orders fail on a paper venue whose session is not established and each releases its
slot; the breaker (threshold 5) opens; the following orders are refused before dispatch.
The real OrderAdapter and the real R47 maker are driven book by book and the maker's
pending counter and quoting are read at the end.
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

import _rig

SRC = _rig.pin_tree()

import _order_rig as rig


async def run(inputs, directory):
    chain = _rig.Chain()
    attempts = []

    def failing_place_order(*args, **kwargs):
        attempts.append(1)
        raise RuntimeError(inputs["broker_error"])

    adapter, sink = rig.build_adapter(rig.order_config(directory, inputs["breaker_threshold"]), failing_place_order)
    maker = rig.build_maker(inputs["strategy_max_pos"], inputs["spread_threshold_pts"])
    maker.seed_local_pos({inputs["symbol"]: inputs["carried_position"]})
    cap = inputs["strategy_max_pos"] + inputs["carried_position"]
    source = rig.IntentSource()
    context = source.context()
    symbol = inputs["symbol"]
    breaker_rejections = 0
    breaker_rejections_released = 0
    sells_after_pin = 0
    pinned = False
    breaker_open_seen = False
    for step in range(inputs["books"]):
        bid = inputs["first_bid"] + step * inputs["step_scaled"]
        ask = inputs["first_ask"] + step * inputs["step_scaled"]
        intents = rig.new_intents(maker.handle_event(context, rig.book(symbol, bid, ask)))
        if pinned:
            sells_after_pin += sum(1 for intent in intents if intent.side == rig.Side.SELL)
        for intent in intents:
            opened_before = adapter.circuit_breaker.is_open()
            await adapter.execute(rig.command(intent))
            feedbacks = rig.drain(sink)
            if opened_before:
                breaker_rejections += 1
                breaker_rejections_released += sum(1 for f in feedbacks if not f.was_approved)
            for feedback in feedbacks:
                maker.on_risk_feedback(feedback)
        breaker_open_seen = breaker_open_seen or adapter.circuit_breaker.is_open()
        pinned = pinned or maker._pending_sell.get(symbol, 0) >= cap
    pending_sell = maker._pending_sell.get(symbol, 0)
    chain.mark("session_errors_release_slots_until_breaker_opens", breaker_open_seen and attempts != [])
    chain.mark("breaker_open_rejection_without_release", breaker_rejections > 0 and breaker_rejections_released == 0)
    chain.mark("pending_sell_pinned_at_cap", pending_sell >= cap)
    chain.mark("maker_stops_quoting", pinned and sells_after_pin == 0)
    return chain, {"pending_sell_qty": pending_sell, "breaker_open": breaker_open_seen}


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    with tempfile.TemporaryDirectory() as temp, rig.patched_infrastructure():
        os.chdir(temp)
        chain, end_state = asyncio.run(run(inputs, Path(temp)))
    _rig.emit(SRC, chain, end_state)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
