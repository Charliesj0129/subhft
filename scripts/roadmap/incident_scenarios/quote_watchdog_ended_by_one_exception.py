"""2026-09-08: one transient SDK error inside a quote watchdog iteration ended stall detection for the process.

The facade's logged_in read raises once on the first watchdog iteration, the way the shioaji Rust core raised
"Already mutably borrowed" during a reconnect. The quote gap is already past the no-data threshold, so a watchdog
thread that is still running marks the stall. The scenario reports whether the thread lived to do so.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import _rig

SRC = _rig.pin_tree()

from hft_platform.core import timebase
from hft_platform.feed_adapter.shioaji import quote_runtime as qr


class SdkFacadeStub:
    """Stands in for the broker-facing client; the watchdog loop and its recovery gate run unmodified."""

    def __init__(self, inputs):
        self.api = object()
        self.metrics = None
        self.tick_callback = None
        self._callbacks_registered = False
        self._logged_in_reads = 0
        self._sdk_error_on_read = inputs["error_on_watchdog_read"]
        self._sdk_error_text = inputs["sdk_error"]
        self.sdk_error_raised = False
        self.pending_marks = []
        self.alive_metric = []
        self._quote_watchdog_running = False
        self._quote_watchdog_thread = None
        self._quote_watchdog_interval_s = inputs["interval_s"]
        self._quote_no_data_s = inputs["quote_no_data_s"]
        self._market_open_grace_s = 0.0
        self._last_quote_data_ts = timebase.now_s() - inputs["last_quote_age_s"]
        self._quote_version_mode = "auto"
        self._quote_version = "v0"
        self._quote_version_strict = False
        self._quote_version_lock = threading.Lock()

    @property
    def logged_in(self):
        self._logged_in_reads += 1
        if self._logged_in_reads == self._sdk_error_on_read:
            self.sdk_error_raised = True
            raise RuntimeError(self._sdk_error_text)
        return True

    def _set_thread_alive_metric(self, name, alive):
        self.alive_metric.append((name, bool(alive)))

    def _update_quote_pending_metrics(self):
        return None

    def _is_market_open_grace_period(self):
        return False

    def _allow_quote_recovery(self, reason):
        return True

    def _mark_quote_pending(self, reason):
        self.pending_marks.append(reason)

    def _supports_quote_v0(self):
        return False


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    facade = SdkFacadeStub(inputs)
    runtime = qr.QuoteRuntime.__new__(qr.QuoteRuntime)
    runtime._client = facade
    runtime.start_quote_watchdog()
    thread = facade._quote_watchdog_thread
    deadline = time.monotonic() + inputs["observe_timeout_s"]
    while time.monotonic() < deadline and not facade.pending_marks and thread.is_alive():
        time.sleep(0.005)
    detected = bool(facade.pending_marks)
    chain = _rig.Chain()
    error_raised = chain.mark("sdk_error_raised_in_iteration", facade.sdk_error_raised)
    chain.mark("watchdog_loop_exited", error_raised and not thread.is_alive())
    chain.mark("stall_detection_lost", not detected)
    facade._quote_watchdog_running = False
    thread.join(timeout=2.0)
    _rig.emit(SRC, chain, {"stall_detected_after_sdk_error": detected})


if __name__ == "__main__":
    main(Path(sys.argv[1]))
