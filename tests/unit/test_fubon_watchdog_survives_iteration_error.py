"""One bad iteration must not end the Fubon quote watchdog thread.

`FubonQuoteRuntime.start_quote_watchdog._watch` had no exception handling, so a
single error in an iteration ended the thread and the facade lost its
"no data" warning until the next restart. HFT-T001 (scripts/check_discipline.py)
flagged it; the Shioaji quote watchdog got the same repair in #487.
"""

from __future__ import annotations

import time
from unittest.mock import MagicMock

import pytest
import structlog.testing

from hft_platform.feed_adapter.fubon.quote_runtime import FubonQuoteRuntime


def _wait_for(predicate, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.002)
    return False


def test_a_raising_iteration_does_not_end_the_watchdog(monkeypatch: pytest.MonkeyPatch):
    rt = FubonQuoteRuntime(MagicMock(name="sdk"))
    reads = {"n": 0}

    def _flaky_last_data_ts(_self):
        reads["n"] += 1
        if reads["n"] == 1:
            raise RuntimeError("transient")
        return 0.0  # no data seen yet: the iteration just continues

    # Installed after construction: the instance attribute set in __init__ is shadowed by the property.
    monkeypatch.setattr(FubonQuoteRuntime, "_last_data_ts", property(_flaky_last_data_ts), raising=False)

    with structlog.testing.capture_logs() as logs:
        rt.start_quote_watchdog(timeout_s=0.01)
        thread = rt._watchdog_thread
        try:
            survived = _wait_for(lambda: reads["n"] >= 4)
            alive = thread is not None and thread.is_alive()
        finally:
            rt.stop()
            if thread is not None:
                thread.join(timeout=3.0)

    assert survived, f"watchdog stopped after the first failure (iterations={reads['n']})"
    assert alive
    failures = [e for e in logs if e.get("event") == "fubon_quote_watchdog_iteration_failed"]
    assert failures, f"the failure must be logged; saw {[e.get('event') for e in logs]}"
    assert failures[0]["error_type"] == "RuntimeError"
