"""Shutdown makes data durable before it asks the broker to log out.

The SDK's ``logout()`` can block for good, and it was seen holding the whole interpreter while it did, so no timeout in
this process can rescue work that is still queued behind it. Everything that must survive runs first.
"""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import MagicMock

import pytest
from structlog.testing import capture_logs

from hft_platform.feed_adapter.shioaji.quote_connection_pool import QuoteConnectionPool
from tests.unit.test_graceful_shutdown import _make_system_with_mocks

pytestmark = pytest.mark.unit


class _Client:
    """A broker client whose logout blocks its thread until ``release`` is set."""

    def __init__(self, events: list[str], name: str, release: threading.Event | None = None) -> None:
        self._events = events
        self._name = name
        self._release = release
        self.logouts = 0

    def close(self, logout: bool = False) -> None:
        if not logout:
            self._events.append(f"{self._name}_feed_closed")
            return
        self.logouts += 1
        self._events.append(f"{self._name}_logout")
        if self._release is not None:
            self._release.wait()


def _system(events: list[str], md_client: _Client, order_client: _Client):
    """A system whose recorder holds one unwritten batch until it is told to stop."""
    system = _make_system_with_mocks()
    system.md_client = md_client
    system.order_client = order_client
    system.recorder.running = True

    async def _recorder() -> None:
        while system.recorder.running:
            await asyncio.sleep(0.005)
        events.append("last_batch_written")

    system.tasks["recorder"] = asyncio.create_task(_recorder())
    system._open_journal = MagicMock()
    system._open_journal.close.side_effect = lambda: events.append("journal_closed")
    system.bootstrapper.teardown.side_effect = lambda: events.append("lease_released")
    return system


async def _until(condition) -> None:
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.005)


@pytest.mark.asyncio
async def test_a_logout_that_never_returns_loses_no_data_and_is_named_in_the_log():
    """A timer also releases the logout, so that the test ends when the logout blocks the event loop itself."""
    events: list[str] = []
    release = threading.Event()
    rescue = threading.Timer(3.0, lambda: (events.append("rescued"), release.set()))
    rescue.daemon = True
    rescue.start()
    system = _system(events, _Client(events, "md", release), _Client(events, "order"))
    try:
        with capture_logs() as logs:
            stop = asyncio.create_task(system.stop_async())
            await _until(lambda: "order_logout" in events)
            assert "rescued" not in events, "the logout blocked the event loop"
            await _until(system._logouts["order_client"].is_set)
            assert not stop.done()
            stop.cancel()
            with pytest.raises(asyncio.CancelledError):
                await stop
    finally:
        rescue.cancel()
        release.set()

    assert events.index("last_batch_written") < events.index("md_logout")
    system.evidence_writer.record_transition.assert_called_once()
    assert [log["clients"] for log in logs if log["event"] == "broker_logout_unfinished"] == [["md_client"]]


@pytest.mark.asyncio
async def test_a_normal_stop_writes_data_then_logs_out_then_releases_the_lease():
    events: list[str] = []
    system = _system(events, _Client(events, "md"), _Client(events, "order"))

    await system.stop_async()

    assert events[:3] == ["md_feed_closed", "last_batch_written", "journal_closed"]
    assert sorted(events[3:5]) == ["md_logout", "order_logout"]
    assert events[5:] == ["lease_released"]


@pytest.mark.asyncio
async def test_overlapping_stops_log_out_once():
    """The launcher and ``run()`` each call ``stop_async``, and the calls overlap."""
    events: list[str] = []
    md_client, order_client = _Client(events, "md"), _Client(events, "order")
    system = _system(events, md_client, order_client)

    await asyncio.gather(system.stop_async(), system.stop_async(), system.stop_async())

    assert (md_client.logouts, order_client.logouts) == (1, 1)


def _pool(facades: list[MagicMock]) -> QuoteConnectionPool:
    pool = QuoteConnectionPool.__new__(QuoteConnectionPool)
    pool._clients = facades
    pool._shard_dir = ""
    return pool


def test_one_stuck_connection_does_not_stop_the_other_three_from_logging_out():
    release = threading.Event()
    closed = [threading.Event() for _ in range(4)]
    facades = [MagicMock() for _ in range(4)]
    facades[0].close.side_effect = lambda logout: release.wait()
    for facade, done in zip(facades[1:], closed[1:], strict=True):
        facade.close.side_effect = lambda logout, done=done: done.set()

    caller = threading.Thread(target=_pool(facades).logout, daemon=True)
    caller.start()
    try:
        assert all(done.wait(5) for done in closed[1:])
        assert caller.is_alive()
    finally:
        release.set()
    caller.join(5)
    assert not caller.is_alive()


def test_a_failed_logout_is_logged_with_its_connection():
    facades = [MagicMock(), MagicMock()]
    facades[0].close.side_effect = RuntimeError("no session")

    with capture_logs() as logs:
        _pool(facades).logout()

    assert {log["conn_id"] for log in logs if log["event"] == "Connection logout started"} == {0, 1}
    assert [(log["conn_id"], log["error"]) for log in logs if log["event"] == "Close failed"] == [(0, "no session")]
    assert [log["conn_id"] for log in logs if log["event"] == "Connection closed"] == [1]
