"""2026-09-07/08: a broker transport failure produced no platform error event.

A ShioajiClient built by its own constructor runs the real _register_callbacks against a fake SDK api. Quote
and event registration are stubbed because they are not the mechanism under test; the
session-down registration and its handler are the real methods. The fake SDK fires whatever
session-down handler the platform registered when the transport fails, as the SDK does, and
writes to its own stderr when none is registered. What reaches the structured logger and the
session-down counter is observed, not assumed.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

import _rig

SRC = _rig.pin_tree()

import hft_platform.feed_adapter.shioaji.quote_runtime as quote_runtime_module
from hft_platform.feed_adapter.shioaji.client import ShioajiClient
from hft_platform.feed_adapter.shioaji.quote_runtime import QuoteRuntime


class FakeSdkApi:
    """Stands in for the broker SDK object: records the session-down setter and fires it on transport failure."""

    def __init__(self):
        self.session_down_handler = None
        self.stderr_lines = []

    def set_session_down_callback(self, handler):
        self.session_down_handler = handler

    def set_event_callback(self, handler):
        return None

    def transport_failure(self, sessions):
        for _ in range(sessions):
            self.stderr_lines.append("Connect attempt timed out")
        if self.session_down_handler is None:
            return False
        self.session_down_handler()
        return True


class Counter:
    def __init__(self):
        self.value = 0

    def inc(self, amount=1):
        self.value += amount


class RecordingLogger:
    """Structured-logger stand-in that keeps every error-level event it is asked to emit."""

    def __init__(self):
        self.errors = []

    def error(self, event, **kwargs):
        self.errors.append(event)

    def warning(self, event, **kwargs):
        return None

    def info(self, event, **kwargs):
        return None

    def debug(self, event, **kwargs):
        return None


def build_client(api):
    """A real ShioajiClient from its own constructor, so the handler wiring under test is the platform's."""
    symbols_path = Path(tempfile.mkdtemp(prefix="incident_session_down_")) / "symbols.yaml"
    symbols_path.write_text("symbols: []\n", encoding="utf-8")
    client = ShioajiClient(str(symbols_path), {})
    client.api = api
    client._record_crash_signature = lambda *args, **kwargs: None
    client._register_quote_callbacks = lambda: True
    client._register_event_callback = lambda: True
    client._quote_api = lambda: api
    client.metrics = MagicMock()
    client.metrics.shioaji_session_down_total = Counter()
    runtime = QuoteRuntime.__new__(QuoteRuntime)
    runtime._client = client
    client._init_quote_runtime = lambda: None
    client._quote_runtime = runtime
    return client


def run(inputs):
    chain = _rig.Chain()
    api = FakeSdkApi()
    client = build_client(api)
    recorder = RecordingLogger()
    quote_runtime_module.logger = recorder
    client._register_callbacks(lambda *args, **kwargs: None)
    registered = api.session_down_handler is not None
    chain.mark("session_down_handler_not_registered", not registered)
    fired = api.transport_failure(inputs["failed_sessions"])
    chain.mark("transport_failure_silent_on_platform", not fired and len(api.stderr_lines) > 0 and not recorder.errors)
    end_state = {
        "platform_error_events": len(recorder.errors),
        "session_down_counter": client.metrics.shioaji_session_down_total.value,
    }
    return chain, end_state


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    chain, end_state = run(inputs)
    _rig.emit(SRC, chain, end_state)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
