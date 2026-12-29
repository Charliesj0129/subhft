"""2026-07-25: a failed re-login in the preventive session refresh ends the refresh thread for good.

A quote facade is logged in and its SessionRuntime refresh thread is running. The thread reaches
its preventive refresh at 14:50 Taipei time, outside trading hours, and the broker rejects the
re-login once with a connection-limit error. The clock, the sleep and the broker SDK are replaced;
the refresh loop, the login ladder and the refresh itself are the platform's own code. Observed:
whether the thread keeps looping after the failure, whether the facade logs back in, and whether
the loop recovers it.
"""

from __future__ import annotations

import datetime as dt
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import _rig

SRC = _rig.pin_tree()

from hft_platform.core import timebase
from hft_platform.feed_adapter.shioaji import session_runtime as session_runtime_mod
from hft_platform.feed_adapter.shioaji.session_runtime import SessionRuntime


class FakeBrokerApi:
    """The broker SDK object: login fails for the configured number of calls, then succeeds."""

    def __init__(self, failing_logins: int, error: str) -> None:
        self.failing_logins = failing_logins
        self.error = error
        self.login_log: list[str] = []
        self.logouts = 0

    def login(self, api_key=None, secret_key=None, subscribe_trade=None, **kwargs) -> bool:
        if self.failing_logins > 0:
            self.failing_logins -= 1
            self.login_log.append("failed")
            raise RuntimeError(self.error)
        self.login_log.append("ok")
        return True

    def logout(self) -> bool:
        self.logouts += 1
        return True


class FakeFacade:
    """The client attributes the refresh path reads and writes, with the quote-side calls stubbed out."""

    def __init__(self, api: FakeBrokerApi, metrics: MagicMock, inputs: dict) -> None:
        self.api = api
        self.metrics = metrics
        self.logged_in = False
        self.ca_active = False
        self._last_login_error = None
        self._contracts_ready = False
        self._last_session_refresh_ts = 0.0
        self._session_refresh_running = False
        self._session_refresh_thread = None
        self._session_refresh_interval_s = float(inputs["refresh_interval_s"])
        self._session_refresh_check_interval_s = float(inputs["check_interval_s"])
        self._session_refresh_holiday_aware = False
        self._session_refresh_jitter_frac = 0.0
        self._session_relogin_backoff_s = float(inputs["relogin_backoff_s"])
        self._session_relogin_poll_s = float(inputs["relogin_poll_s"])
        self._session_refresh_stagger_gap_s = 0.0
        self._session_refresh_stagger_timeout_s = 120.0
        self._login_retry_max = 0
        self._login_timeout_s = 20.0
        self._callbacks_registered = False
        self.fetch_contract = False
        self.activate_ca = False
        self.contracts_ready = True
        self.subscribe_trade = True
        self.tick_callback = lambda *args, **kwargs: None
        self.thread_alive: dict[str, bool] = {}
        self.resubscribes = 0
        self.ca_path = None
        self.contracts_timeout = 10000

    def _safe_call_with_timeout(self, name, fn, timeout_s):
        try:
            return True, fn(), None, False
        except Exception as exc:
            return False, None, exc, False

    def _sanitize_metric_label(self, value, *, fallback: str) -> str:
        return str(value) if value else fallback

    def _record_api_latency(self, op, start_ns, ok=True) -> None:
        return None

    def _ensure_session_lock(self) -> bool:
        return True

    def _release_session_lock(self) -> None:
        return None

    def _set_thread_alive_metric(self, thread_name: str, alive: bool) -> None:
        self.thread_alive[thread_name] = alive

    def _ensure_callbacks(self, cb) -> None:
        self._callbacks_registered = True

    def _resubscribe_all(self) -> None:
        self.resubscribes += 1

    def _start_quote_watchdog(self) -> None:
        return None

    def _verify_quotes_flowing(self, timeout_s=None) -> bool:
        return True


class ReplayClock:
    """Replaces the wall clock and the refresh thread's sleep: each sleep advances the clock and counts a wake-up."""

    def __init__(self, start_ts: float, wakes_after_failure: int, wake_cap: int) -> None:
        self.now = start_ts
        self.wakes = 0
        self.wakes_after_failure = 0
        self.wakes_after_failure_target = wakes_after_failure
        self.wake_cap = wake_cap
        self.stopped_by_scenario = False
        self.facade: FakeFacade | None = None

    def current(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.wakes += 1
        self.now += float(seconds)
        if self.facade is None:
            return
        if "failed" in self.facade.api.login_log:
            self.wakes_after_failure += 1
        done = self.wakes_after_failure >= self.wakes_after_failure_target or self.wakes >= self.wake_cap
        if done and self.facade._session_refresh_running:
            self.facade._session_refresh_running = False
            self.stopped_by_scenario = True


def run(inputs: dict) -> tuple[_rig.Chain, dict]:
    chain = _rig.Chain()
    os.environ["SHIOAJI_API_KEY"] = "replay-api-key"
    os.environ["SHIOAJI_SECRET_KEY"] = "replay-secret-key"
    start_ts = dt.datetime.fromisoformat(inputs["clock_start"]).timestamp()
    clock = ReplayClock(start_ts, inputs["wakes_after_failure"], inputs["wake_cap"])
    timebase.now_s = clock.current
    session_runtime_mod.time = SimpleNamespace(sleep=clock.sleep, perf_counter_ns=time.perf_counter_ns)
    metrics = MagicMock()
    api = FakeBrokerApi(0, inputs["login_error"])
    facade = FakeFacade(api, metrics, inputs)
    clock.facade = facade
    runtime = SessionRuntime(facade)
    runtime.login_with_retry()
    facade._last_session_refresh_ts = start_ts - 2 * inputs["refresh_interval_s"]
    api.failing_logins = inputs["failing_logins"]
    runtime.start_session_refresh_thread()
    thread = facade._session_refresh_thread
    thread.join(timeout=60)
    failed = "failed" in api.login_log
    recovered = sum(
        1 for call in metrics.session_refresh_total.labels.call_args_list if call.kwargs.get("result") == "recovered"
    )
    exited_on_own = not clock.stopped_by_scenario and not thread.is_alive()
    chain.mark("preventive_refresh_login_failed", failed)
    chain.mark("refresh_thread_exits_on_failed_relogin", failed and exited_on_own)
    chain.mark("facade_recovered_by_refresh_loop", failed and recovered > 0)
    end_state = {
        "facade_logged_in": bool(facade.logged_in),
        "refresh_loop_kept_running": clock.wakes_after_failure > 0,
    }
    return chain, end_state


def main(fixture_dir: Path) -> None:
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    with tempfile.TemporaryDirectory() as temp:
        os.chdir(temp)
        chain, end_state = run(inputs)
    _rig.emit(SRC, chain, end_state)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
