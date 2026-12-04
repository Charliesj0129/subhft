from __future__ import annotations

import threading
from unittest.mock import MagicMock

from hft_platform.contracts.strategy import StormGuardState
from hft_platform.risk.storm_guard import StormGuard


def test_halt_callback_fires_before_slow_transition_publication() -> None:
    publication_started = threading.Event()
    release_publication = threading.Event()
    callback_fired = threading.Event()
    guard = StormGuard(on_halt_callback=callback_fired.set)
    guard.metrics = MagicMock()

    def slow_publish(_state: int) -> None:
        publication_started.set()
        assert release_publication.wait(5)

    guard.metrics.stormguard_mode.labels.return_value.set.side_effect = slow_publish
    thread = threading.Thread(target=guard.trigger_halt, args=("test slow publication",), daemon=True)
    thread.start()
    try:
        assert publication_started.wait(5)
        assert guard.state == StormGuardState.HALT
        assert callback_fired.is_set()
    finally:
        release_publication.set()
        thread.join(5)
    assert not thread.is_alive()
