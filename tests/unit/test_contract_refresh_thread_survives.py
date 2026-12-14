"""One failing contract refresh must not kill the refresh thread.

Production, 2026-12-13: THESHOW lost container egress and every facade's login
state went stale. `ContractsRuntime.refresh_contracts_and_symbols` called
`_read_contract_status(api)`, which does `getattr(api, "Contracts", None)`. On a logged-out
shioaji 1.7.x facade that attribute access *raises* `shioaji.AuthError("Not authenticated")`
(a `getattr` default only absorbs `AttributeError`). Nothing caught it:

* the exception left the hourly loop, and `Exception in thread shioaji-contract-refresh`
  was the only trace;
* it was raised after `_contract_refresh_lock` was taken and before the `try` that
  releases it, so the lock leaked and every later refresh would have been
  "skipped_locked";
* `_contract_refresh_running` and the `shioaji_thread_alive` gauge stayed True, so
  a dead thread reported itself alive and `start_contract_refresh_thread` refused
  to start a replacement.

These tests pin each half: the status read is total, the loop survives a pass
that raises, and a thread that does exit stops claiming to be alive.
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, PropertyMock, call

import pytest
import structlog.testing

from hft_platform.feed_adapter.shioaji import contracts_runtime as cr
from hft_platform.feed_adapter.shioaji.contracts_runtime import ContractsRuntime, _read_contract_status


class AuthError(Exception):
    """Stand-in with the same name as `shioaji.AuthError`."""


def _exception_types() -> list[type[Exception]]:
    types: list[type[Exception]] = [AuthError, RuntimeError]
    try:
        import shioaji
    except ImportError:  # pragma: no cover - shioaji is a hard dependency in CI
        return types
    types.append(shioaji.AuthError)
    return types


def _logged_out_api(exc: Exception) -> MagicMock:
    """An api whose `Contracts` attribute raises, as a logged-out shioaji does."""
    api = MagicMock()
    type(api).Contracts = PropertyMock(side_effect=exc)
    return api


# --------------------------------------------------------------------------- #
# _read_contract_status                                                        #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("exc_type", _exception_types(), ids=lambda t: t.__name__)
def test_status_read_on_a_logged_out_api_reports_instead_of_raising(exc_type):
    api = _logged_out_api(exc_type("Not authenticated"))

    assert _read_contract_status(api) == f"unavailable:{exc_type.__name__}"


def test_status_read_survives_a_status_attribute_that_raises():
    contracts = MagicMock()
    type(contracts).status = PropertyMock(side_effect=AuthError("Not authenticated"))
    api = MagicMock()
    api.Contracts = contracts

    assert _read_contract_status(api) == "unavailable:AuthError"


def test_status_read_still_reports_a_missing_contract_store():
    api = MagicMock()
    api.Contracts = None

    assert _read_contract_status(api) == "missing"


def test_status_read_still_returns_the_sdk_status_text():
    api = MagicMock()
    api.Contracts.status = "FetchStatus.Fetched"

    assert _read_contract_status(api) == "FetchStatus.Fetched"


# --------------------------------------------------------------------------- #
# refresh_contracts_and_symbols on a logged-out api                            #
# --------------------------------------------------------------------------- #


def _client(tmp_path: Path) -> MagicMock:
    client = MagicMock()
    client.api = MagicMock()
    client.conn_id = "c1"
    client.config_path = str(tmp_path / "symbols.yaml")
    client._contract_cache_path = str(tmp_path / "contracts.json")
    client._contract_refresh_status_path = str(tmp_path / "status.json")
    client._contract_refresh_lock = threading.Lock()
    client._contract_refresh_version = 0
    client._contract_refresh_last_diff = {}
    client._contract_refresh_resubscribe_policy = "none"
    client._contract_refresh_s = 0.0  # every pass of the loop is due
    client._contract_refresh_running = False
    client._contract_refresh_thread = None
    client._contract_fetch_stagger_gap_s = 0.0
    client._contract_fetch_stagger_timeout_s = 5.0
    client.metrics = MagicMock()
    client.logged_in = False
    client.symbols = []
    client.subscribed_codes = set()
    return client


def test_refresh_on_a_logged_out_api_neither_raises_nor_leaks_the_lock(tmp_path: Path):
    client = _client(tmp_path)
    client.api = _logged_out_api(AuthError("Not authenticated"))

    with structlog.testing.capture_logs() as logs:
        ContractsRuntime(client).refresh_contracts_and_symbols()

    assert client._contract_refresh_lock.locked() is False, "a leaked lock turns every later refresh into a skip"
    read = [e for e in logs if e.get("event") == "contract_refresh_reading_sdk_contracts"]
    assert read, "the refresh must get past the status read on a logged-out api"
    assert read[0]["status"] == "unavailable:AuthError"


# --------------------------------------------------------------------------- #
# The refresh thread                                                           #
# --------------------------------------------------------------------------- #


@pytest.fixture(autouse=True)
def _fast_poll(monkeypatch):
    """The loop sleeps 60 s per pass; make a pass take a millisecond instead."""
    real_sleep = time.sleep

    class _FastClock:
        def __getattr__(self, name):
            return getattr(time, name)

        @staticmethod
        def sleep(_seconds):
            real_sleep(0.001)

    monkeypatch.setattr(cr, "time", _FastClock())


class _InstrumentableRuntime(ContractsRuntime):
    """ContractsRuntime declares __slots__; a plain subclass gets a __dict__ so methods can be stubbed."""


def _runtime(client: MagicMock) -> ContractsRuntime:
    runtime = _InstrumentableRuntime(client)
    runtime.register_contract_event_callback = MagicMock()
    runtime.is_contract_cache_stale = MagicMock(return_value=False)
    runtime.write_refresh_status = MagicMock()
    return runtime


def _wait_for(predicate, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.002)
    return False


@contextmanager
def _started(runtime: ContractsRuntime, client: MagicMock):
    runtime.start_contract_refresh_thread()
    thread = client._contract_refresh_thread
    assert isinstance(thread, threading.Thread)
    try:
        yield thread
    finally:
        client._contract_refresh_running = False
        thread.join(timeout=3.0)


class _FlakyRefresh:
    """Raises on the listed call numbers (1-based), succeeds otherwise."""

    def __init__(self, raise_on: set[int], exc: BaseException):
        self.raise_on = raise_on
        self.exc = exc
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if self.calls in self.raise_on:
            raise self.exc


def test_a_failing_scheduled_refresh_does_not_end_the_thread(tmp_path: Path):
    """The 2026-12-13 shape: AuthError out of a pass. Reaching call 6 is the proof."""
    client = _client(tmp_path)
    runtime = _runtime(client)
    flaky = _FlakyRefresh({1, 2}, AuthError("Not authenticated"))
    runtime.refresh_contracts_and_symbols = flaky

    with _started(runtime, client) as thread:
        survived = _wait_for(lambda: flaky.calls >= 6)
        assert survived, f"refresh thread stopped after the first failure (calls={flaky.calls})"
        assert thread.is_alive()
        assert client._contract_refresh_running is True


def test_a_failing_startup_refresh_does_not_end_the_thread(tmp_path: Path):
    client = _client(tmp_path)
    runtime = _runtime(client)
    runtime.is_contract_cache_stale = MagicMock(return_value=True)
    flaky = _FlakyRefresh({1}, AuthError("Not authenticated"))
    runtime.refresh_contracts_and_symbols = flaky

    with _started(runtime, client) as thread:
        # Call 1 is the startup pass that raised; any later call came from the loop.
        assert _wait_for(lambda: flaky.calls >= 3), f"loop never ran after a failed startup pass ({flaky.calls})"
        assert thread.is_alive()


def test_a_failed_pass_is_logged_with_its_exception_type(tmp_path: Path):
    client = _client(tmp_path)
    runtime = _runtime(client)
    flaky = _FlakyRefresh({1}, AuthError("Not authenticated"))
    runtime.refresh_contracts_and_symbols = flaky

    with structlog.testing.capture_logs() as logs:
        with _started(runtime, client):
            assert _wait_for(lambda: flaky.calls >= 2)

    failures = [entry for entry in logs if entry.get("event") == "contract_refresh_loop_iteration_failed"]
    assert failures, f"no structured failure event; saw {[e.get('event') for e in logs]}"
    entry = failures[0]
    assert entry["error_type"] == "AuthError"
    assert "Not authenticated" in entry["error"]
    assert entry["trigger"] == "scheduled"
    assert entry["log_level"] == "error"
    assert entry.get("exc_info"), "the traceback must be attached (logger.exception)"


def test_a_failed_pass_is_visible_in_the_status_file_and_the_error_counter(tmp_path: Path):
    """rules.yaml alerts on contract_refresh_total{result="error"}; a loop failure must feed it."""
    client = _client(tmp_path)
    runtime = _runtime(client)
    flaky = _FlakyRefresh({1}, AuthError("Not authenticated"))
    runtime.refresh_contracts_and_symbols = flaky

    with _started(runtime, client):
        assert _wait_for(lambda: flaky.calls >= 2)

    client.metrics.contract_refresh_total.labels.assert_any_call(result="error")
    results = [c.kwargs.get("result") for c in runtime.write_refresh_status.call_args_list]
    assert "error" in results
    errors = [c.kwargs.get("error") for c in runtime.write_refresh_status.call_args_list if c.kwargs.get("error")]
    assert any("AuthError" in e for e in errors)


def test_a_failed_pass_does_not_retry_every_poll(tmp_path: Path):
    """The next attempt is still one refresh interval away, not one poll away."""
    client = _client(tmp_path)
    client._contract_refresh_s = 3600.0
    runtime = _runtime(client)
    flaky = _FlakyRefresh(set(range(1, 1000)), AuthError("Not authenticated"))
    runtime.refresh_contracts_and_symbols = flaky
    runtime.is_contract_cache_stale = MagicMock(return_value=True)

    with _started(runtime, client):
        # Startup pass fails (call 1). Let the loop poll many times.
        assert _wait_for(lambda: flaky.calls >= 1)
        time.sleep(0.2)

    assert flaky.calls == 1, "a failing pass must wait out the refresh interval before the next attempt"


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_thread_that_exits_stops_claiming_to_be_alive(tmp_path: Path):
    """If the thread ever does end, the flag and gauge must say so.

    SystemExit is not an Exception, so it gets past the per-pass handler and
    ends the thread -- the case the finally block exists for. (pytest reports a
    SystemExit in a thread as an unhandled-thread-exception warning; that is the
    point of the test, so the warning is silenced here.)
    """
    client = _client(tmp_path)
    runtime = _runtime(client)
    runtime.refresh_contracts_and_symbols = _FlakyRefresh({1}, SystemExit())

    runtime.start_contract_refresh_thread()
    thread = client._contract_refresh_thread
    thread.join(timeout=5.0)

    assert not thread.is_alive(), "precondition: the thread has ended"
    assert client._contract_refresh_running is False, "a dead thread must not leave the running flag set"
    assert client._set_thread_alive_metric.call_args_list[-1] == call("contract_refresh", False)


def test_a_clean_stop_clears_the_alive_metric(tmp_path: Path):
    client = _client(tmp_path)
    runtime = _runtime(client)
    runtime.refresh_contracts_and_symbols = MagicMock()

    with _started(runtime, client):
        assert _wait_for(lambda: runtime.refresh_contracts_and_symbols.call_count >= 2)

    assert client._set_thread_alive_metric.call_args_list[0] == call("contract_refresh", True)
    assert client._set_thread_alive_metric.call_args_list[-1] == call("contract_refresh", False)


# --------------------------------------------------------------------------- #
# The refresh lock is released on every exit                                   #
# --------------------------------------------------------------------------- #
#
# The lock used to be taken at the top of refresh_contracts_and_symbols and released in a finally
# ~330 lines further down. An exception raised between the two, or by the finally's own work before
# its release line, left the lock held for good and every later pass logged skipped_locked.


def _skipped_locked(logs: list[dict]) -> list[dict]:
    return [e for e in logs if e.get("event") == "contract_refresh_skipped_locked"]


def test_an_error_between_taking_the_lock_and_the_rebuild_does_not_leak_it(tmp_path: Path, monkeypatch):
    client = _client(tmp_path)
    client.config_path = str(tmp_path / "hft_quote_pool_x" / "symbols_group_0.yaml")  # pool-shard mode
    runtime = ContractsRuntime(client)
    monkeypatch.setattr(cr, "_acquire_rebuild_slot", MagicMock(side_effect=RuntimeError("slot wait failed")))

    with pytest.raises(RuntimeError, match="slot wait failed"):
        runtime.refresh_contracts_and_symbols()

    assert client._contract_refresh_lock.locked() is False, "the failed pass leaked the lock"

    client.config_path = str(tmp_path / "symbols.yaml")  # a later, ordinary pass
    with structlog.testing.capture_logs() as logs:
        runtime.refresh_contracts_and_symbols()
    assert _skipped_locked(logs) == [], "every pass after the leak was skipped"
    assert client._contract_refresh_lock.locked() is False


def test_an_error_in_the_resubscribe_decision_does_not_leak_the_lock(tmp_path: Path, monkeypatch):
    """The final finally does real work (the resubscribe decision) before the line that releases."""
    client = _client(tmp_path)
    client._contract_refresh_resubscribe_policy = "diff"
    runtime = ContractsRuntime(client)
    monkeypatch.setattr(cr, "_diff_should_resubscribe", MagicMock(side_effect=RuntimeError("decision failed")))

    with pytest.raises(RuntimeError, match="decision failed"):
        runtime.refresh_contracts_and_symbols()

    assert client._contract_refresh_lock.locked() is False, "the failed pass leaked the lock"


def test_an_error_in_the_shared_rebuild_slot_release_does_not_leak_the_lock(tmp_path: Path, monkeypatch):
    client = _client(tmp_path)
    client.config_path = str(tmp_path / "hft_quote_pool_x" / "symbols_group_0.yaml")
    runtime = ContractsRuntime(client)
    monkeypatch.setattr(cr, "_acquire_rebuild_slot", MagicMock(return_value=True))
    monkeypatch.setattr(cr, "_take_shared_rebuild", MagicMock(return_value=None))
    monkeypatch.setattr(cr, "_publish_shared_rebuild", MagicMock())
    monkeypatch.setattr(cr, "_release_rebuild_slot", MagicMock(side_effect=RuntimeError("slot release failed")))

    with pytest.raises(RuntimeError, match="slot release failed"):
        runtime.refresh_contracts_and_symbols()

    assert client._contract_refresh_lock.locked() is False, "the failed pass leaked the lock"


def test_a_normal_pass_releases_the_lock_before_it_writes_the_status(tmp_path: Path):
    """The early release is on purpose: the status file must not report the lock busy."""
    client = _client(tmp_path)
    runtime = ContractsRuntime(client)

    runtime.refresh_contracts_and_symbols()

    assert client._contract_refresh_lock.locked() is False
    assert client._contract_refresh_last_status["lock_busy"] is False
    assert client._contract_refresh_last_status["result"] == "ok"


def test_a_pass_that_finds_the_lock_taken_skips_and_does_not_release_the_holders_lock(tmp_path: Path):
    client = _client(tmp_path)
    runtime = ContractsRuntime(client)
    assert client._contract_refresh_lock.acquire(blocking=False)  # another thread's pass

    with structlog.testing.capture_logs() as logs:
        runtime.refresh_contracts_and_symbols()

    assert len(_skipped_locked(logs)) == 1
    assert client._contract_refresh_lock.locked() is True, "a skipped pass released a lock it never took"


def test_a_lock_hold_releases_at_most_once():
    lock = threading.Lock()
    hold = cr._LockHold(lock)
    assert hold.acquire() is True
    hold.release()
    assert lock.locked() is False

    assert lock.acquire(blocking=False)  # the next holder
    hold.release()  # a second release must not free it
    assert lock.locked() is True


def test_a_lock_hold_that_failed_to_acquire_never_releases():
    lock = threading.Lock()
    assert lock.acquire(blocking=False)
    hold = cr._LockHold(lock)

    assert hold.acquire() is False
    hold.release()

    assert lock.locked() is True
