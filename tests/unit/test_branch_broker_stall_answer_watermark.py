"""Branch test for order/broker_stall.py: the answer watermark never moves back."""

from __future__ import annotations

from hft_platform.order.broker_stall import BrokerStallTracker


class _Clock:
    def __init__(self, now: int = 0) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now


def test_answered_earlier_stamp_does_not_rewind_last_answer_watermark():
    clock = _Clock(1_000)
    tracker = BrokerStallTracker(clock=clock)
    token_a = tracker.sent()
    clock.now = 2_000
    token_b = tracker.sent()
    clock.now = 2_500
    tracker.sent()
    clock.now = 3_000
    tracker.answered(token_b)

    clock.now = 2_600
    tracker.answered(token_a)

    clock.now = 4_000
    assert tracker.silence_ns() == 1_000


def test_answered_unknown_token_still_advances_watermark_once():
    clock = _Clock(5_000)
    tracker = BrokerStallTracker(clock=clock)
    tracker.sent()

    clock.now = 6_000
    tracker.answered(999)

    clock.now = 6_500
    assert tracker.inflight() == 1
    assert tracker.silence_ns() == 500
