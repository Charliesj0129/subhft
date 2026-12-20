"""2026-08-31: dispatch failures that never reached the broker leave both pending slots held.

R47 quotes both sides of one book. The buy fails with an expired-token error (not
retried) and the sell with a session-not-established error (retried until exhausted).
Neither registers a phantom order and neither is answered with feedback in the incident;
the maker's pending counters stay at 1/1 and later books produce no further order attempts.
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
from hft_platform.feed_adapter.shioaji_client import sj


def build_error(spec):
    if spec["kind"] == "TokenError":
        return sj.TokenError(spec["message"])
    return ConnectionError(spec["message"])


def action_of(args, kwargs):
    values = [*args, *kwargs.values()]
    for value in values:
        text = str(getattr(value, "value", value))
        if text in ("Buy", "Sell"):
            return text
    return ""


async def run(inputs, directory):
    chain = _rig.Chain()
    attempts = {"Buy": 0, "Sell": 0}
    errors = {"Buy": build_error(inputs["buy_error"]), "Sell": build_error(inputs["sell_error"])}

    def failing_place_order(*args, **kwargs):
        action = action_of(args, kwargs)
        attempts[action] = attempts.get(action, 0) + 1
        raise errors[action]

    adapter, sink = rig.build_adapter(rig.order_config(directory, inputs["breaker_threshold"]), failing_place_order)
    maker = rig.build_maker(inputs["strategy_max_pos"], inputs["spread_threshold_pts"])
    context = rig.IntentSource().context()
    symbol = inputs["symbol"]
    first = rig.new_intents(maker.handle_event(context, rig.book(symbol, inputs["first_bid"], inputs["first_ask"])))
    feedback_count = 0
    for intent in first:
        await adapter.execute(rig.command(intent))
        feedbacks = rig.drain(sink)
        feedback_count += len(feedbacks)
        for feedback in feedbacks:
            maker.on_risk_feedback(feedback)
    pending = (maker._pending_buy.get(symbol, 0), maker._pending_sell.get(symbol, 0))
    first_book_attempts = dict(attempts)
    attempts_before_later = sum(attempts.values())
    for step in range(1, inputs["later_books"] + 1):
        bid = inputs["first_bid"] + step * inputs["step_scaled"]
        ask = inputs["first_ask"] + step * inputs["step_scaled"]
        for intent in rig.new_intents(maker.handle_event(context, rig.book(symbol, bid, ask))):
            await adapter.execute(rig.command(intent))
            for feedback in rig.drain(sink):
                maker.on_risk_feedback(feedback)
    requoted = sum(attempts.values()) > attempts_before_later
    chain.mark("token_error_not_retried", first_book_attempts["Buy"] == 1)
    chain.mark("session_error_retried_until_exhausted", first_book_attempts["Sell"] == 3)
    chain.mark("failed_dispatch_answered_without_feedback", feedback_count == 0)
    chain.mark("both_pending_slots_held", pending == (1, 1))
    chain.mark("no_further_order_attempts", pending == (1, 1) and not requoted)
    return chain, {"pending_buy": pending[0], "pending_sell": pending[1], "requoted_after_failure": requoted}


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    with tempfile.TemporaryDirectory() as temp, rig.patched_infrastructure():
        os.chdir(temp)
        chain, end_state = asyncio.run(run(inputs, Path(temp)))
    _rig.emit(SRC, chain, end_state)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
