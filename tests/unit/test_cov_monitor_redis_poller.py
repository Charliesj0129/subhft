"""Poll, replay, reconnect and key-cache behaviour of RedisPoller with a scripted client."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from hft_platform.monitor import _redis_poller as rp
from hft_platform.monitor._redis_poller import RedisPoller

NOW_NS = 100_000_000_000


class _ScriptedClient:
    def __init__(self) -> None:
        self.host = "redis.invalid"
        self.port = 6379
        self.connected = False
        self.requests: list[tuple[str, ...]] = []
        self.pipelines: list[tuple[tuple[str, ...], ...]] = []
        self.request_replies: list[object] = []
        self.pipeline_replies: list[list[object]] = []
        self.request_error: Exception | None = None
        self.pipeline_error: Exception | None = None
        self.connect_error: Exception | None = None
        self.connect_calls = 0
        self.close_calls = 0

    def connect(self) -> None:
        self.connect_calls += 1
        if self.connect_error is not None:
            raise self.connect_error
        self.connected = True

    def close(self) -> None:
        self.close_calls += 1
        self.connected = False

    def request(self, *parts: str):
        self.requests.append(parts)
        if self.request_error is not None:
            raise self.request_error
        return self.request_replies.pop(0)

    def pipeline(self, *commands: tuple[str, ...]):
        self.pipelines.append(commands)
        if self.pipeline_error is not None:
            raise self.pipeline_error
        return self.pipeline_replies.pop(0)


def _row(symbol: str, ingest_ts: int) -> str:
    return json.dumps(
        {
            "symbol": symbol,
            "ingest_ts": ingest_ts,
            "bids_price": [210_000_000],
            "asks_price": [210_500_000],
            "bids_vol": [10],
            "asks_vol": [8],
            "price_scaled": 0,
            "volume": 1,
        }
    )


def _heartbeat(age_s: float) -> str:
    return json.dumps({"ts_ns": NOW_NS - int(age_s * 1e9)})


@pytest.fixture
def clock(monkeypatch):
    state = {"now": 1000.0}
    monkeypatch.setattr(rp, "time", SimpleNamespace(monotonic=lambda: state["now"]))
    monkeypatch.setattr(rp, "timebase", SimpleNamespace(now_ns=lambda: NOW_NS))
    return state


def _poller(symbols=("TMFC6", "TXFC6"), **kwargs):
    poller = RedisPoller(host="redis.invalid", port=6379, symbols=symbols, **kwargs)
    client = _ScriptedClient()
    poller._client = client
    return poller, client


def test_properties_and_close_delegate_to_client():
    poller, client = _poller()
    client.connected = True
    poller._last_error = "boom"
    poller._retry_count = 4
    poller._heartbeat_stale = True

    assert poller.connected is True
    assert poller.last_error == "boom"
    assert poller.retry_count == 4
    assert poller.heartbeat_stale is True

    poller.close()

    assert client.close_calls == 1
    assert poller.connected is False


def test_connect_resets_retry_state():
    poller, client = _poller()
    poller._retry_count = 5
    poller._next_retry_at = 9_999.0

    poller.connect()

    assert client.connect_calls == 1
    assert poller.retry_count == 0
    assert poller._next_retry_at == 0.0


def test_constructor_normalises_prefix_and_limits():
    poller, _ = _poller(key_prefix="mon:l1:::", ring_size=0, batch_limit=-5)

    assert poller._hb_key == "mon:l1:heartbeat"
    assert poller._ring_size == 1
    assert poller._batch_limit == 1


def test_poll_without_cursors_does_not_touch_redis():
    poller, client = _poller()

    assert poller.poll({}) == {}
    assert client.requests == []


def test_poll_skips_ring_fetch_when_latest_is_not_newer_than_cursor(clock):
    poller, client = _poller()
    poller._retry_count = 3
    client.request_replies = [[_heartbeat(1.0), _row("TMFC6", 500), None]]

    rows = poller.poll({"TMFC6": 500, "TXFC6": 0})

    assert rows == {"TMFC6": [], "TXFC6": []}
    assert client.pipelines == []
    assert client.requests == [("MGET", "monitor:l1:heartbeat", "monitor:l1:latest:TMFC6", "monitor:l1:latest:TXFC6")]
    assert poller.retry_count == 0
    assert poller.heartbeat_stale is False


def test_poll_returns_new_rows_oldest_first_and_filters_stale_ring_entries(clock):
    poller, client = _poller(ring_size=64, batch_limit=10)
    client.request_replies = [[_heartbeat(1.0), _row("TMFC6", 400), _row("TXFC6", 90)]]
    client.pipeline_replies = [[[_row("TMFC6", 400), None, _row("TMFC6", 300), _row("TMFC6", 100)]]]

    rows = poller.poll({"TMFC6": 150, "TXFC6": 100})

    assert client.pipelines == [(("LRANGE", "monitor:l1:ring:TMFC6", "0", "9"),)]
    assert [r.ingest_ts for r in rows["TMFC6"]] == [300, 400]
    assert rows["TXFC6"] == []


def test_poll_tolerates_empty_ring_reply_and_unknown_symbol_keys(clock):
    poller, client = _poller(symbols=())
    client.request_replies = [[_heartbeat(1.0), _row("NEWSYM", 50)]]
    client.pipeline_replies = [[None]]

    rows = poller.poll({"NEWSYM": 0})

    assert rows == {"NEWSYM": []}
    assert client.requests[0] == ("MGET", "monitor:l1:heartbeat", "monitor:l1:latest:NEWSYM")
    assert client.pipelines == [(("LRANGE", "monitor:l1:ring:NEWSYM", "0", "199"),)]
    assert poller._ring_keys_cache["NEWSYM"] == "monitor:l1:ring:NEWSYM"
    assert poller._latest_keys_cache["NEWSYM"] == "monitor:l1:latest:NEWSYM"


def test_poll_with_empty_mget_reply_marks_heartbeat_stale(clock):
    poller, client = _poller()
    client.request_replies = [[]]

    rows = poller.poll({"TMFC6": 0})

    assert rows == {"TMFC6": []}
    assert poller.heartbeat_stale is True


@pytest.mark.parametrize("failing", ["request", "pipeline"])
def test_poll_failure_raises_connection_error_and_schedules_backoff(clock, failing):
    poller, client = _poller()
    client.request_replies = [[_heartbeat(1.0), _row("TMFC6", 400), None]]
    if failing == "request":
        client.request_error = RuntimeError("socket gone")
    else:
        client.pipeline_error = RuntimeError("socket gone")

    with pytest.raises(ConnectionError, match="Redis poll failed: socket gone") as info:
        poller.poll({"TMFC6": 0, "TXFC6": 0})

    assert isinstance(info.value.__cause__, RuntimeError)
    assert poller.retry_count == 1
    assert poller.last_error == "socket gone"
    assert client.close_calls == 1
    assert poller.remaining_backoff_seconds() == 2.0


@pytest.mark.parametrize("raw", [None, "not json", '{"other": 1}', "{}", '{"ts_ns": "soon"}'])
def test_missing_or_malformed_heartbeat_is_stale(clock, raw):
    poller, client = _poller()
    client.request_replies = [[raw, None, None]]

    poller.poll({"TMFC6": 0, "TXFC6": 0})

    assert poller.heartbeat_stale is True


@pytest.mark.parametrize(("age_s", "stale"), [(1.0, False), (15.0, False), (15.5, True), (600.0, True)])
def test_heartbeat_age_threshold(clock, age_s, stale):
    poller, client = _poller()
    client.request_replies = [[_heartbeat(age_s), None, None]]

    poller.poll({"TMFC6": 0, "TXFC6": 0})

    assert poller.heartbeat_stale is stale


def test_fetch_recent_valid_returns_oldest_first_filtered_by_min_ts(clock):
    poller, client = _poller(ring_size=50)
    client.request_replies = [[_row("TMFC6", 500), None, _row("TMFC6", 300), _row("TMFC6", 100)]]
    poller._retry_count = 2

    rows = poller.fetch_recent_valid("TMFC6", limit=20, min_ingest_ts=200)

    assert [r.ingest_ts for r in rows] == [300, 500]
    assert client.requests == [("LRANGE", "monitor:l1:ring:TMFC6", "0", "19")]
    assert poller.retry_count == 0


@pytest.mark.parametrize(("limit", "expected_end"), [(0, "0"), (-3, "0"), (1, "0"), (500, "49")])
def test_fetch_recent_valid_clamps_limit_to_ring(clock, limit, expected_end):
    poller, client = _poller(ring_size=50)
    client.request_replies = [None]

    rows = poller.fetch_recent_valid("TMFC6", limit=limit)

    assert rows == []
    assert client.requests[0][-1] == expected_end


def test_fetch_recent_valid_failure_raises_connection_error(clock):
    poller, client = _poller()
    client.request_error = OSError("reset")

    with pytest.raises(ConnectionError, match="Redis replay failed: reset"):
        poller.fetch_recent_valid("TMFC6", limit=5)

    assert poller.retry_count == 1
    assert poller.last_error == "reset"
    assert client.close_calls == 1
    assert poller.remaining_backoff_seconds() == 2.0


def test_fetch_recent_valid_rejects_undecodable_row(clock):
    poller, client = _poller()
    client.request_replies = [["{broken"]]

    with pytest.raises(ConnectionError, match="Redis replay failed"):
        poller.fetch_recent_valid("TMFC6", limit=5)

    assert poller.retry_count == 1


def test_try_reconnect_raises_once_retry_budget_is_spent(clock):
    poller, client = _poller(max_retries=2)
    poller._retry_count = 2
    poller._last_error = "refused"

    with pytest.raises(RuntimeError, match="after 2 attempts: refused"):
        poller.try_reconnect()

    assert client.connect_calls == 0


def test_try_reconnect_waits_for_backoff_window(clock):
    poller, client = _poller()
    poller._retry_count = 1
    poller._next_retry_at = clock["now"] + 5.0

    assert poller.try_reconnect() is False
    assert client.connect_calls == 0

    clock["now"] += 5.0

    assert poller.try_reconnect() is True
    assert client.connect_calls == 1
    assert poller.retry_count == 0


def test_try_reconnect_failure_records_error_and_extends_backoff(clock):
    poller, client = _poller()
    client.connect_error = OSError("refused")

    assert poller.try_reconnect() is False

    assert poller.retry_count == 1
    assert poller.last_error == "refused"
    assert poller.remaining_backoff_seconds() == 2.0


@pytest.mark.parametrize(("retries", "seconds"), [(0, 1), (1, 2), (3, 8), (4, 16), (5, 30), (12, 30)])
def test_backoff_doubles_up_to_thirty_seconds(retries, seconds):
    poller, _ = _poller()
    poller._retry_count = retries

    assert poller.get_backoff_seconds() == seconds


def test_remaining_backoff_never_negative(clock):
    poller, _ = _poller()
    poller._next_retry_at = clock["now"] - 50.0

    assert poller.remaining_backoff_seconds() == 0.0


def test_decode_row_defaults_missing_and_null_fields():
    row = RedisPoller._decode_row('{"symbol": "TMFC6", "ingest_ts": "77", "price_scaled": null, "volume": null}')

    assert (row.symbol, row.ingest_ts, row.price_scaled, row.volume) == ("TMFC6", 77, 0, 0)
    assert (row.bids_price, row.asks_price, row.bids_vol, row.asks_vol) == ([], [], [], [])
