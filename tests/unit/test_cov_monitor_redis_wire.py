"""RESP decoding errors and the blocking Redis client connect/close/request paths."""

from __future__ import annotations

import io
import socket

import pytest

from hft_platform.monitor import _redis_wire as rw
from hft_platform.monitor._redis_wire import RedisClient, encode_resp, read_resp


class _FakeStream:
    def __init__(self, response: bytes = b"") -> None:
        self._reader = io.BytesIO(response)
        self.written = bytearray()
        self.closed = False
        self.write_error: Exception | None = None
        self.close_error: Exception | None = None

    def read(self, size: int = -1) -> bytes:
        return self._reader.read(size)

    def readline(self) -> bytes:
        return self._reader.readline()

    def write(self, data: bytes) -> int:
        if self.write_error is not None:
            raise self.write_error
        self.written.extend(data)
        return len(data)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True
        if self.close_error is not None:
            raise self.close_error


class _FakeSocket:
    def __init__(self, stream: _FakeStream) -> None:
        self._stream = stream
        self.timeout: float | None = None
        self.closed = False
        self.makefile_args: tuple | None = None
        self.close_error: Exception | None = None

    def settimeout(self, value: float) -> None:
        self.timeout = value

    def makefile(self, mode: str, buffering: int) -> _FakeStream:
        self.makefile_args = (mode, buffering)
        return self._stream

    def close(self) -> None:
        self.closed = True
        if self.close_error is not None:
            raise self.close_error


def _install_connection(monkeypatch, response: bytes = b""):
    stream = _FakeStream(response)
    sock = _FakeSocket(stream)
    calls: list[tuple] = []

    def fake_create_connection(address, timeout):
        calls.append((address, timeout))
        return sock

    monkeypatch.setattr(rw.socket, "create_connection", fake_create_connection)
    return sock, stream, calls


def test_read_resp_rejects_unknown_prefix():
    with pytest.raises(RuntimeError, match="unsupported redis response prefix: b'!'"):
        read_resp(io.BytesIO(b"!oops\r\n"))


def test_read_resp_decodes_invalid_utf8_with_replacement():
    assert read_resp(io.BytesIO(b"$2\r\n\xff\xfe\r\n")) == chr(0xFFFD) * 2


def test_read_resp_nested_null_elements():
    stream = io.BytesIO(b"*3\r\n$-1\r\n*-1\r\n*1\r\n:7\r\n")

    assert read_resp(stream) == [None, None, [7]]


def test_encode_resp_counts_bytes_not_characters_and_stringifies_parts():
    assert encode_resp("SET", "ké", 5) == b"*3\r\n$3\r\nSET\r\n$3\r\nk\xc3\xa9\r\n$1\r\n5\r\n"


def test_client_normalises_constructor_arguments():
    client = RedisClient("redis.invalid", "6380", password="pw", timeout_s="1.5")

    assert (client.host, client.port, client.password, client.timeout_s) == ("redis.invalid", 6380, "pw", 1.5)
    assert client.connected is False


def test_connect_opens_socket_with_timeout_and_buffered_stream(monkeypatch):
    sock, stream, calls = _install_connection(monkeypatch)
    client = RedisClient("redis.invalid", 6380, timeout_s=2.5)

    client.connect()

    assert calls == [(("redis.invalid", 6380), 2.5)]
    assert sock.timeout == 2.5
    assert sock.makefile_args == ("rwb", 4096)
    assert client.connected is True
    assert bytes(stream.written) == b""


def test_connect_twice_reuses_the_open_connection(monkeypatch):
    _, _, calls = _install_connection(monkeypatch)
    client = RedisClient("redis.invalid", 6380)

    client.connect()
    client.connect()

    assert len(calls) == 1


def test_connect_with_password_authenticates_first(monkeypatch):
    _, stream, _ = _install_connection(monkeypatch, b"+OK\r\n")
    client = RedisClient("redis.invalid", 6380, password="placeholder-pw")

    client.connect()

    assert bytes(stream.written) == encode_resp("AUTH", "placeholder-pw")
    assert client.connected is True


def test_connect_with_rejected_password_surfaces_redis_error(monkeypatch):
    _, stream, _ = _install_connection(monkeypatch, b"-ERR invalid password\r\n")
    client = RedisClient("redis.invalid", 6380, password="placeholder-bad")

    with pytest.raises(RuntimeError, match="redis error: ERR invalid password"):
        client.connect()

    assert bytes(stream.written) == encode_resp("AUTH", "placeholder-bad")


def test_close_releases_stream_and_socket_and_is_repeatable(monkeypatch):
    sock, stream, _ = _install_connection(monkeypatch)
    client = RedisClient("redis.invalid", 6380)
    client.connect()

    client.close()
    client.close()

    assert stream.closed is True
    assert sock.closed is True
    assert client.connected is False
    assert client._stream is None


def test_close_without_connection_is_a_noop():
    client = RedisClient("redis.invalid", 6380)

    client.close()

    assert client.connected is False


def test_close_closes_socket_even_when_stream_close_fails(monkeypatch):
    sock, stream, _ = _install_connection(monkeypatch)
    client = RedisClient("redis.invalid", 6380)
    client.connect()
    stream.close_error = OSError("flush failed")

    with pytest.raises(OSError, match="flush failed"):
        client.close()

    assert sock.closed is True
    assert client.connected is False
    assert client._stream is None


def test_close_resets_socket_even_when_socket_close_fails(monkeypatch):
    sock, stream, _ = _install_connection(monkeypatch)
    client = RedisClient("redis.invalid", 6380)
    client.connect()
    sock.close_error = OSError("reset")

    with pytest.raises(OSError, match="reset"):
        client.close()

    assert stream.closed is True
    assert client.connected is False


def test_close_with_socket_but_no_stream_only_closes_socket(monkeypatch):
    sock, _, _ = _install_connection(monkeypatch)
    client = RedisClient("redis.invalid", 6380)
    client._sock = sock

    client.close()

    assert sock.closed is True
    assert client.connected is False


def test_request_writes_command_and_returns_decoded_reply(monkeypatch):
    _, stream, _ = _install_connection(monkeypatch, b"$5\r\nhello\r\n")
    client = RedisClient("redis.invalid", 6380)

    reply = client.request("GET", "key")

    assert reply == "hello"
    assert bytes(stream.written) == encode_resp("GET", "key")


def test_request_without_stream_on_open_socket_raises(monkeypatch):
    sock, _, _ = _install_connection(monkeypatch)
    client = RedisClient("redis.invalid", 6380)
    client._sock = sock

    with pytest.raises(RuntimeError, match="redis stream not available"):
        client.request("PING")


@pytest.mark.parametrize("error", [BrokenPipeError("pipe"), ConnectionResetError("reset"), socket.timeout("slow")])
def test_request_transport_error_closes_connection_and_wraps_error(monkeypatch, error):
    sock, stream, _ = _install_connection(monkeypatch)
    client = RedisClient("redis.invalid", 6380)
    client.connect()
    stream.write_error = error

    with pytest.raises(RuntimeError, match="redis connection lost") as info:
        client.request("PING")

    assert info.value.__cause__ is error
    assert sock.closed is True
    assert client.connected is False


def test_request_protocol_error_does_not_drop_the_connection(monkeypatch):
    sock, _, _ = _install_connection(monkeypatch, b"-WRONGTYPE bad\r\n")
    client = RedisClient("redis.invalid", 6380)

    with pytest.raises(RuntimeError, match="redis error: WRONGTYPE bad"):
        client.request("GET", "k")

    assert sock.closed is False
    assert client.connected is True


def test_pipeline_sends_one_write_and_reads_every_reply(monkeypatch):
    _, stream, _ = _install_connection(monkeypatch, b"+OK\r\n:3\r\n$1\r\nx\r\n")
    client = RedisClient("redis.invalid", 6380)

    replies = client.pipeline(("SET", "a", "1"), ("INCR", "n"), ("GET", "b"))

    assert replies == ["OK", 3, "x"]
    assert bytes(stream.written) == encode_resp("SET", "a", "1") + encode_resp("INCR", "n") + encode_resp("GET", "b")


def test_pipeline_without_stream_on_open_socket_raises(monkeypatch):
    sock, _, _ = _install_connection(monkeypatch)
    client = RedisClient("redis.invalid", 6380)
    client._sock = sock

    with pytest.raises(RuntimeError, match="redis stream not available"):
        client.pipeline(("PING",))


def test_pipeline_transport_error_closes_connection_and_wraps_error(monkeypatch):
    sock, stream, _ = _install_connection(monkeypatch)
    client = RedisClient("redis.invalid", 6380)
    client.connect()
    stream.write_error = OSError("boom")

    with pytest.raises(RuntimeError, match="redis connection lost: boom"):
        client.pipeline(("PING",))

    assert sock.closed is True
    assert client.connected is False
