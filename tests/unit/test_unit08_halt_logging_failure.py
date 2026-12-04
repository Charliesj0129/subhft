from __future__ import annotations

import pytest

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side, StormGuardState
from hft_platform.risk import storm_guard


def test_halt_marks_inflight_dispatch_when_transition_logging_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    callbacks: list[str] = []
    guard = storm_guard.StormGuard(on_halt_callback=lambda: callbacks.append("halt"))
    intent = OrderIntent(1, "s", "X", IntentType.NEW, Side.BUY, 10000, 1)
    accepted, _, ticket = guard.begin_dispatch(intent)
    assert accepted and ticket is not None
    original_warning = storm_guard.logger.warning

    def fail_transition_log(event: str, **kwargs: object) -> None:
        if event == "StormGuard Transition":
            raise RuntimeError("logging unavailable")
        original_warning(event, **kwargs)

    monkeypatch.setattr(storm_guard.logger, "warning", fail_transition_log)
    guard.trigger_halt("logging fault")

    assert guard.state == StormGuardState.HALT
    assert guard.end_dispatch(ticket)
    assert callbacks == ["halt"]
