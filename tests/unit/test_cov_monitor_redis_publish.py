"""Serialize errors, drop logging, worker loop and heartbeat paths of MonitorLivePublisher."""

from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from hft_platform.monitor import _redis_publish as rpub
from hft_platform.monitor._redis_publish import MonitorLivePublisher

NOW_NS = 123_456_789


class _RecordingClient:
    def __init__(self, publisher: MonitorLivePublisher | None = None) -> None:
        self.publisher = publisher
        self.pipelines: list[tuple[tuple[str, ...], ...]] = []
        self.requests: list[tuple[str, ...]] = []
        self.close_calls = 0
        self.pipeline_error: Exception | None = None
        self.request_error: Exception | None = None
        self.stop_after_pipelines: int | None = None
        self.stop_on_close = False

    def pipeline(self, *commands: tuple[str, ...]):
        self.pipelines.append(commands)
        if self.pipeline_error is not None:
            raise self.pipeline_error
        if self.stop_after_pipelines is not None and len(self.pipelines) >= self.stop_after_pipelines:
            self.publisher._running = False
        return ["OK"] * len(commands)

    def request(self, *parts: str):
        self.requests.append(parts)
        if self.request_error is not None:
            raise self.request_error
        return "OK"

    def close(self) -> None:
        self.close_calls += 1
        if self.stop_on_close:
            self.publisher._running = False


def _publisher(**kwargs) -> tuple[MonitorLivePublisher, _RecordingClient]:
    publisher = MonitorLivePublisher(host="redis.invalid", port=6379, **kwargs)
    client = _RecordingClient(publisher)
    publisher._client = client
    return publisher, client


def _payload(symbol: str = "TMFC6", **overrides) -> dict:
    payload = {
        "symbol": symbol,
        "ingest_ts": 1000,
        "bids_price": [210_000_000],
        "asks_price": [210_500_000],
        "bids_vol": [10],
        "asks_vol": [8],
        "price_scaled": 0,
        "volume": 1,
    }
    payload.update(overrides)
    return payload


@pytest.fixture
def clock(monkeypatch):
    state = {"now": 1000.0}
    monkeypatch.setattr(rpub, "time", SimpleNamespace(monotonic=lambda: state["now"]))
    monkeypatch.setattr(rpub, "timebase", SimpleNamespace(now_ns=lambda: NOW_NS))
    return state


def test_serialize_failure_is_counted_logged_sparsely_and_never_enqueued(module_log_sink):
    events = module_log_sink(rpub)
    publisher, _ = _publisher()
    publisher._running = True

    publisher.publish_market_data(_payload(ingest_ts="not-a-number"))
    publisher.publish_market_data(_payload(ingest_ts="not-a-number"))

    assert publisher._serialize_errors == 2
    assert publisher._queue.qsize() == 0
    warnings = [e for e in events if e["event"] == "monitor_live_serialize_error"]
    assert len(warnings) == 1
    assert warnings[0]["total_errors"] == 1
    assert "not-a-number" in warnings[0]["error"]


def test_serialize_failure_logs_again_on_the_hundred_and_first_error(module_log_sink):
    events = module_log_sink(rpub)
    publisher, _ = _publisher()
    publisher._running = True
    publisher._serialize_errors = 100

    publisher.publish_market_data(_payload(volume=object()))

    assert publisher._serialize_errors == 101
    warnings = [e for e in events if e["event"] == "monitor_live_serialize_error"]
    assert [e["total_errors"] for e in warnings] == [101]


def test_queue_full_drops_are_logged_only_on_first_of_each_hundred(module_log_sink):
    events = module_log_sink(rpub)
    publisher, _ = _publisher(queue_size=1)
    publisher._running = True
    capacity = publisher._queue.maxsize
    for index in range(capacity):
        publisher.publish_market_data(_payload(ingest_ts=index + 1))
    assert publisher.dropped == 0

    publisher.publish_market_data(_payload())
    publisher.publish_market_data(_payload())

    assert publisher.dropped == 2
    assert publisher._queue.qsize() == capacity
    drops = [e for e in events if e["event"] == "monitor_live_drop"]
    assert [e["dropped"] for e in drops] == [1]


def test_close_without_start_closes_client_and_stops_publishing():
    publisher, client = _publisher()
    publisher._running = True

    publisher.close()

    assert client.close_calls == 1
    assert publisher._thread is None
    publisher.publish_market_data(_payload())
    assert publisher._queue.qsize() == 0


def test_worker_loop_publishes_queued_items_in_order_and_sends_one_heartbeat(clock):
    publisher, client = _publisher(ring_size=64)
    client.stop_after_pipelines = 2
    publisher._running = True
    publisher.publish_market_data(_payload("TMFC6", ingest_ts=1))
    publisher.publish_market_data(_payload("TXFC6", ingest_ts=2))

    publisher._run()

    assert publisher.published == 2
    assert [cmds[0][1] for cmds in client.pipelines] == [
        "monitor:l1:latest:TMFC6",
        "monitor:l1:latest:TXFC6",
    ]
    assert [command[0] for command in client.pipelines[0]] == ["SET", "LPUSH", "LTRIM"]
    assert len(client.requests) == 1
    op, key, body, ex, ttl = client.requests[0]
    assert (op, key, ex, ttl) == ("SET", "monitor:l1:heartbeat", "EX", "15")
    assert json.loads(body) == {"ts_ns": NOW_NS, "pid": os.getpid()}
    assert publisher._last_heartbeat == 1000.0


def test_worker_loop_failure_logs_closes_client_and_does_not_count_publish(module_log_sink, clock):
    events = module_log_sink(rpub)
    publisher, client = _publisher()
    client.pipeline_error = RuntimeError("redis down")
    client.stop_on_close = True
    publisher._running = True
    publisher.publish_market_data(_payload())

    publisher._run()

    assert publisher.published == 0
    assert client.close_calls == 1
    assert client.requests == []
    failures = [e for e in events if e["event"] == "monitor_live_publish_failed"]
    assert [e["error"] for e in failures] == ["redis down"]


def test_worker_loop_exits_immediately_when_not_running():
    publisher, client = _publisher()
    publisher.publish_market_data(_payload())

    publisher._run()

    assert client.pipelines == []


def test_heartbeat_failure_is_swallowed_and_retried_on_next_call(module_log_sink, clock):
    events = module_log_sink(rpub)
    publisher, client = _publisher()
    client.request_error = OSError("refused")

    publisher._maybe_heartbeat()

    assert publisher._last_heartbeat == 0.0
    assert [e["event"] for e in events] == ["monitor_heartbeat_failed"]

    client.request_error = None
    publisher._maybe_heartbeat()

    assert publisher._last_heartbeat == 1000.0
    assert len(client.requests) == 2


def test_heartbeat_waits_for_interval_between_writes(clock):
    publisher, client = _publisher()

    publisher._maybe_heartbeat()
    clock["now"] += 4.9
    publisher._maybe_heartbeat()
    clock["now"] += 0.1
    publisher._maybe_heartbeat()

    assert len(client.requests) == 2
    assert publisher._last_heartbeat == 1005.0


def test_publish_bytes_builds_keys_once_and_trims_ring_to_configured_size():
    publisher, client = _publisher(ring_size=100)
    body = json.dumps({"symbol": "TMFC6"}).encode()

    publisher._publish_bytes("TMFC6", body)
    publisher._publish_bytes("TMFC6", body)

    assert publisher._latest_keys == {"TMFC6": "monitor:l1:latest:TMFC6"}
    assert publisher._ring_keys == {"TMFC6": "monitor:l1:ring:TMFC6"}
    expected = (
        ("SET", "monitor:l1:latest:TMFC6", body.decode(), "EX", "300"),
        ("LPUSH", "monitor:l1:ring:TMFC6", body.decode()),
        ("LTRIM", "monitor:l1:ring:TMFC6", "0", "99"),
    )
    assert client.pipelines == [expected, expected]


def test_ring_size_has_a_floor_of_sixteen_and_prefix_is_normalised():
    publisher, client = _publisher(ring_size=1, key_prefix="mon:l1::")

    publisher._publish_bytes("A", b"{}")

    assert client.pipelines[0][2] == ("LTRIM", "mon:l1:ring:A", "0", "15")


def test_publish_now_serialises_the_legacy_dict_payload():
    publisher, client = _publisher()

    publisher._publish_now(_payload(price_scaled=None, volume=None))

    commands = client.pipelines[0]
    assert json.loads(commands[0][2]) == {
        "symbol": "TMFC6",
        "ingest_ts": 1000,
        "bids_price": [210_000_000],
        "asks_price": [210_500_000],
        "bids_vol": [10],
        "asks_vol": [8],
        "price_scaled": 0,
        "volume": 0,
    }
