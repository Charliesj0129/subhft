"""The age of an event-loop stall is published while the loop is still blocked, not after."""

from __future__ import annotations

from prometheus_client import REGISTRY

from hft_platform.observability.fault_detector import CriticalFaultDetector, LoopStallProbe


class _Loop:
    """Keeps the detector's callbacks until the test lets the loop run."""

    def __init__(self) -> None:
        self.ready: list = []

    def call_soon_threadsafe(self, callback) -> None:
        self.ready.append(callback)

    def call_later(self, _delay, _callback) -> None:
        return None

    def run(self) -> None:
        ready, self.ready = self.ready, []
        for callback in ready:
            callback()


def test_a_blocked_loop_shows_its_age_until_it_answers() -> None:
    def shown() -> float | None:
        return REGISTRY.get_sample_value("event_loop_stalled_seconds")

    now = [100.0]
    loop = _Loop()
    probe = LoopStallProbe(loop, stall_s=0.05, clock=lambda: now[0])
    detector = CriticalFaultDetector({"event_loop_stall": probe}, clock=lambda: now[0])
    detector.check_once()
    loop.run()
    now[0] += 0.02
    detector.check_once()
    assert not shown()

    for _ in range(150):
        now[0] += 0.02
        detector.check_once()
    assert 2.9 < shown() < 3.1, "the loop has not run once since; the stall is visible already"

    loop.run()
    now[0] += 0.02
    detector.check_once()
    now[0] += 0.02
    detector.check_once()
    assert shown() == 0
