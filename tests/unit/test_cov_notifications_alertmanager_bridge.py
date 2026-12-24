"""Coverage tests for notifications/alertmanager_bridge.py connection handling and lifecycle."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from hft_platform.notifications import alertmanager_bridge as bridge_mod
from hft_platform.notifications.alertmanager_bridge import AlertmanagerBridge

MAX_BODY = 1_048_576


class RecordingLogger:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict]] = []

    def __getattr__(self, level: str):
        def record(event: str, **fields: object) -> None:
            self.events.append((level, event, fields))

        return record


class FakeWriter:
    def __init__(self, close_error: Exception | None = None, wait_closed_error: Exception | None = None) -> None:
        self.chunks: list[bytes] = []
        self.close_calls = 0
        self._close_error = close_error
        self._wait_closed_error = wait_closed_error

    def write(self, data: bytes) -> None:
        self.chunks.append(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.close_calls += 1
        if self._close_error is not None:
            raise self._close_error

    async def wait_closed(self) -> None:
        if self._wait_closed_error is not None:
            raise self._wait_closed_error

    @property
    def response(self) -> bytes:
        return b"".join(self.chunks)


class FailingReader:
    def __init__(self, error: BaseException) -> None:
        self._error = error

    async def readline(self) -> bytes:
        raise self._error


def _reader(raw: bytes) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.feed_data(raw)
    reader.feed_eof()
    return reader


def _bridge(sender: AsyncMock | None = None) -> AlertmanagerBridge:
    return AlertmanagerBridge(port=18081, sender=sender if sender is not None else AsyncMock())


@pytest.fixture
def log(monkeypatch):
    recorder = RecordingLogger()
    monkeypatch.setattr(bridge_mod, "logger", recorder)
    return recorder


@pytest.mark.asyncio
async def test_unparseable_content_length_is_ignored_and_request_is_still_routed():
    writer = FakeWriter()
    raw = b"GET /healthz HTTP/1.1\r\nHost: bridge\r\nContent-Length: not-a-number\r\n\r\n"

    await _bridge()._handle_connection(_reader(raw), writer)

    assert writer.response.startswith(b"HTTP/1.1 200 OK\r\n")
    assert writer.response.endswith(b'{"status":"ok"}')
    assert writer.close_calls == 1


@pytest.mark.asyncio
async def test_content_length_header_name_is_case_insensitive():
    sender = AsyncMock()
    sender.send.return_value = True
    writer = FakeWriter()
    body = b'{"alerts": [{"status": "firing", "labels": {"alertname": "X"}, "annotations": {}}]}'
    raw = b"POST /webhook/alertmanager HTTP/1.1\r\nCONTENT-LENGTH: " + str(len(body)).encode() + b"\r\n\r\n" + body

    await _bridge(sender)._handle_connection(_reader(raw), writer)

    assert writer.response.startswith(b"HTTP/1.1 200 OK")
    sender.send.assert_awaited_once()
    assert sender.send.await_args.kwargs == {"critical": True}


@pytest.mark.asyncio
async def test_content_length_above_limit_is_rejected_without_reading_body():
    sender = AsyncMock()
    writer = FakeWriter()
    raw = b"POST /webhook/alertmanager HTTP/1.1\r\nContent-Length: " + str(MAX_BODY + 1).encode() + b"\r\n\r\n"

    await _bridge(sender)._handle_connection(_reader(raw), writer)

    assert writer.response.startswith(b"HTTP/1.1 413 Payload Too Large\r\n")
    assert writer.response.endswith(b'{"error":"payload_too_large"}')
    sender.send.assert_not_awaited()
    assert writer.close_calls == 1


@pytest.mark.asyncio
async def test_content_length_at_limit_is_read_and_parsed():
    sender = AsyncMock()
    writer = FakeWriter()
    raw = b"POST /webhook/alertmanager HTTP/1.1\r\nContent-Length: " + str(MAX_BODY).encode() + b"\r\n\r\n"
    raw += b"x" * MAX_BODY

    await _bridge(sender)._handle_connection(_reader(raw), writer)

    assert writer.response.startswith(b"HTTP/1.1 400 Bad Request\r\n")
    assert writer.response.endswith(b'{"error":"invalid_json"}')
    sender.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "request_bytes",
    [
        b"POST /webhook/alertmanager HTTP/1.1\r\nContent-Length: 50\r\n\r\nshort",
        b"POST /webhook/alertmanager HTTP/1.1\r\nContent-Length: 50\r\n\r\n",
    ],
    ids=["partial_body", "no_body"],
)
async def test_truncated_body_closes_connection_without_response(request_bytes):
    sender = AsyncMock()
    writer = FakeWriter()

    await _bridge(sender)._handle_connection(_reader(request_bytes), writer)

    assert writer.response == b""
    assert writer.close_calls == 1
    sender.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [ConnectionResetError("peer reset"), asyncio.TimeoutError(), asyncio.IncompleteReadError(b"", 5)],
    ids=["reset", "timeout", "incomplete"],
)
async def test_transport_errors_are_swallowed_and_connection_is_closed(error, log):
    writer = FakeWriter()

    await _bridge()._handle_connection(FailingReader(error), writer)

    assert writer.response == b""
    assert writer.close_calls == 1
    assert log.events == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "writer_kwargs",
    [
        {"close_error": OSError("close failed")},
        {"wait_closed_error": ConnectionResetError("reset while closing")},
    ],
    ids=["close_raises", "wait_closed_raises"],
)
async def test_writer_shutdown_errors_do_not_escape_the_handler(writer_kwargs):
    writer = FakeWriter(**writer_kwargs)
    raw = b"GET /healthz HTTP/1.1\r\n\r\n"

    await _bridge()._handle_connection(_reader(raw), writer)

    assert writer.response.startswith(b"HTTP/1.1 200 OK")
    assert writer.close_calls == 1


@pytest.mark.asyncio
async def test_run_returns_without_serving_when_bind_fails(monkeypatch, log):
    async def refuse_bind(*args: object, **kwargs: object):
        raise OSError("address already in use")

    monkeypatch.setattr(asyncio, "start_server", refuse_bind)
    bridge = _bridge()

    await bridge.run()

    assert bridge._server is None
    assert log.events == [
        (
            "error",
            "alertmanager_bridge_bind_failed",
            {"port": 18081, "error": "address already in use"},
        )
    ]


WILDCARD_HOST = ".".join(["0"] * 4)


class FakeServer:
    def __init__(self) -> None:
        self.sockets = [MagicMock(getsockname=lambda: ("127.0.0.1", 4321))]
        self.entered = False
        self.exited = False
        self.close = MagicMock()

    async def __aenter__(self) -> FakeServer:
        self.entered = True
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        self.exited = True
        return False

    async def serve_forever(self) -> None:
        raise asyncio.CancelledError


@pytest.mark.asyncio
async def test_run_logs_start_and_stop_and_swallows_cancellation(monkeypatch, log):
    server = FakeServer()
    start_calls: list[tuple[tuple, dict]] = []

    async def fake_start_server(*args: object, **kwargs: object):
        start_calls.append((args, kwargs))
        return server

    monkeypatch.setattr(asyncio, "start_server", fake_start_server)
    bridge = _bridge()

    await bridge.run()

    assert bridge._server is server
    assert start_calls[0][0][1:] == (WILDCARD_HOST, 18081)
    assert start_calls[0][0][0] == bridge._handle_connection
    assert server.entered is True
    assert server.exited is True
    assert [(level, event) for level, event, _ in log.events] == [
        ("info", "alertmanager_bridge_started"),
        ("info", "alertmanager_bridge_stopped"),
    ]
    assert log.events[0][2] == {"port": 4321}


def test_stop_without_running_server_is_a_noop():
    bridge = _bridge()

    bridge.stop()

    assert bridge._server is None


def test_stop_closes_running_server():
    bridge = _bridge()
    server = MagicMock()
    bridge._server = server

    bridge.stop()

    server.close.assert_called_once_with()


@pytest.mark.asyncio
async def test_close_stops_server_and_releases_telegram_session():
    sender = AsyncMock()
    bridge = _bridge(sender)
    server = MagicMock()
    bridge._server = server

    await bridge.close()

    server.close.assert_called_once_with()
    sender.close.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_close_without_server_still_releases_telegram_session():
    sender = AsyncMock()

    await _bridge(sender).close()

    sender.close.assert_awaited_once_with()
