from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

from hft_platform.contracts.strategy import StormGuardState
from hft_platform.risk.storm_guard import StormGuard


def test_concurrent_transitions_publish_in_state_order() -> None:
    first_started = threading.Event()
    release_first = threading.Event()
    halt_callback = threading.Event()
    published: list[int] = []
    guard = StormGuard(on_halt_callback=halt_callback.set)
    guard.metrics = MagicMock()

    def publish(state: int) -> None:
        if state == int(StormGuardState.STORM):
            first_started.set()
            assert release_first.wait(5)
        published.append(state)

    guard.metrics.stormguard_mode.labels.return_value.set.side_effect = publish
    storm = threading.Thread(target=guard.trigger_storm, args=("first",))
    halt = threading.Thread(target=guard.trigger_halt, args=("second",))
    storm.start()
    try:
        assert first_started.wait(5)
        halt.start()

        assert halt_callback.wait(5)
    finally:
        release_first.set()
        storm.join(5)
        if halt.ident is not None:
            halt.join(5)
    assert not storm.is_alive() and not halt.is_alive()
    assert guard.state == StormGuardState.HALT
    assert published == [int(StormGuardState.STORM), int(StormGuardState.HALT)]


def test_warm_hold_band_does_not_deadlock_transition_emitter() -> None:
    detector = MagicMock()
    detector.evaluate.return_value = SimpleNamespace(toxicity_score=0.45, burst_detected=False)
    guard = StormGuard(drift_burst_detector=detector)
    guard.state = StormGuardState.WARM
    result: list[StormGuardState] = []
    thread = threading.Thread(target=lambda: result.append(guard.update_with_lob(1000)), daemon=True)
    thread.start()
    thread.join(1)
    assert not thread.is_alive()
    assert result == [StormGuardState.WARM]
