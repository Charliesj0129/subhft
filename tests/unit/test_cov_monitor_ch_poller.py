"""ClickHouse poller of the signal monitor: connect, batched poll, replay, reconnect backoff."""

from __future__ import annotations

import types

import pytest

from hft_platform.monitor import _ch_poller
from hft_platform.monitor._ch_poller import CHPoller, _to_row_view
from hft_platform.monitor._types import RowView


def raw_row(symbol: str, ts: int, bid: int = 100, ask: int = 101) -> tuple:
    return (symbol, ts, [bid], [ask], [3], [4], bid * 100, 7)


class FakeResult:
    def __init__(self, rows: list[tuple]) -> None:
        self.result_rows = rows


class FakeClient:
    """Scripted ClickHouse client: each query pops the next scripted outcome."""

    def __init__(self, outcomes: list | None = None) -> None:
        self.outcomes = list(outcomes or [])
        self.queries: list[tuple[str, dict]] = []
        self.closed = False
        self.close_error: Exception | None = None

    def query(self, sql: str, parameters: dict | None = None) -> FakeResult:
        self.queries.append((sql, parameters))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return FakeResult(outcome)

    def close(self) -> None:
        self.closed = True
        if self.close_error is not None:
            raise self.close_error


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(_ch_poller, "time", types.SimpleNamespace(monotonic=fake.monotonic))
    return fake


def make_poller(symbols=("AAA", "BBB"), client: FakeClient | None = None, **kwargs) -> CHPoller:
    poller = CHPoller("ch.local", 8123, tuple(symbols), **kwargs)
    poller._client = client
    return poller


def test_connect_builds_client_with_credentials_and_resets_retry_state(monkeypatch):
    built: list[dict] = []
    client = FakeClient()

    def get_client(**kwargs):
        built.append(kwargs)
        return client

    monkeypatch.setattr("clickhouse_connect.get_client", get_client)
    poller = CHPoller("ch.local", 8123, ("AAA",), user="alice", password="pw")
    poller._retry_count = 4
    poller._next_retry_at = 55.0

    assert poller.connected is False
    poller.connect()

    assert built == [{"host": "ch.local", "port": 8123, "username": "alice", "password": "pw"}]
    assert poller._client is client
    assert poller.connected is True
    assert poller.retry_count == 0
    assert poller._next_retry_at == 0.0


def test_close_closes_client_and_marks_disconnected():
    client = FakeClient()
    poller = make_poller(client=client)

    poller.close()

    assert client.closed is True
    assert poller.connected is False


def test_close_without_client_is_a_noop():
    poller = make_poller(client=None)

    poller.close()

    assert poller.connected is False


def test_close_swallows_client_close_error_and_still_disconnects():
    client = FakeClient()
    client.close_error = OSError("socket gone")
    poller = make_poller(client=client)

    poller.close()

    assert client.closed is True
    assert poller._client is None


def test_poll_requires_connection():
    poller = make_poller(client=None)

    with pytest.raises(ConnectionError, match="Not connected to ClickHouse"):
        poller.poll({"AAA": 0})


def test_poll_with_no_cursors_skips_the_query():
    client = FakeClient()
    poller = make_poller(client=client)

    assert poller.poll({}) == {}
    assert client.queries == []


def test_poll_partitions_rows_by_symbol_and_filters_by_per_symbol_cursor():
    rows = [
        raw_row("AAA", 90),
        raw_row("AAA", 150),
        raw_row("BBB", 150),
        raw_row("BBB", 250),
        raw_row("ZZZ", 999),
        raw_row("AAA", 300),
    ]
    client = FakeClient([rows])
    poller = make_poller(symbols=("AAA", "BBB"), client=client, batch_limit=50)

    result = poller.poll({"AAA": 100, "BBB": 200})

    assert [r.ingest_ts for r in result["AAA"]] == [150, 300]
    assert [r.ingest_ts for r in result["BBB"]] == [250]
    assert set(result) == {"AAA", "BBB"}
    assert all(isinstance(r, RowView) for r in result["AAA"])
    ((sql, params),) = client.queries
    assert "LIMIT 100" in sql
    assert params == {"symbols": ["AAA", "BBB"], "min_cursor": 100}


def test_poll_clears_previous_results_before_filling_again():
    client = FakeClient([[raw_row("AAA", 150)], [raw_row("BBB", 400)]])
    poller = make_poller(client=client)

    first = poller.poll({"AAA": 100, "BBB": 100})
    assert [r.ingest_ts for r in first["AAA"]] == [150]
    second = poller.poll({"AAA": 100, "BBB": 100})

    assert second["AAA"] == []
    assert [r.ingest_ts for r in second["BBB"]] == [400]


def test_poll_ignores_symbols_the_poller_was_not_built_for():
    client = FakeClient([[raw_row("NEW", 500), raw_row("AAA", 500)]])
    poller = make_poller(symbols=("AAA",), client=client)

    result = poller.poll({"AAA": 0, "NEW": 0})

    assert set(result) == {"AAA"}
    assert [r.ingest_ts for r in result["AAA"]] == [500]


def test_poll_with_poller_built_for_no_symbols_returns_empty_partition():
    client = FakeClient([[raw_row("AAA", 500)]])
    poller = make_poller(symbols=(), client=client)

    assert poller.poll({"AAA": 0}) == {}


def test_poll_with_empty_result_returns_empty_lists():
    client = FakeClient([[]])
    poller = make_poller(client=client)

    assert poller.poll({"AAA": 0}) == {"AAA": [], "BBB": []}


def test_poll_failure_registers_disconnect_and_raises_connection_error(clock):
    client = FakeClient([RuntimeError("boom")])
    poller = make_poller(client=client)

    with pytest.raises(ConnectionError, match="CH query failed: boom") as excinfo:
        poller.poll({"AAA": 0})

    assert isinstance(excinfo.value.__cause__, RuntimeError)
    assert poller.connected is False
    assert poller.retry_count == 1
    assert poller.last_error == "boom"
    assert poller.remaining_backoff_seconds() == 2


def replay_client(ts_rows, row_rows):
    return FakeClient([[(ts,) for ts in ts_rows], row_rows])


def test_fetch_recent_valid_requires_connection():
    poller = make_poller(client=None)

    with pytest.raises(ConnectionError, match="Not connected to ClickHouse"):
        poller.fetch_recent_valid("AAA", 64)


def test_fetch_recent_valid_returns_rows_oldest_first_and_resets_retry_count():
    client = replay_client(
        [3000, 2000, 1000],
        [raw_row("AAA", 1000), raw_row("AAA", 2000), raw_row("AAA", 3000)],
    )
    poller = make_poller(client=client)
    poller._retry_count = 3

    rows = poller.fetch_recent_valid("AAA", 64, min_ingest_ts=500)

    assert [r.ingest_ts for r in rows] == [1000, 2000, 3000]
    assert poller.retry_count == 0
    (ts_sql, ts_params), (rows_sql, rows_params) = client.queries
    assert "LIMIT 64" in ts_sql
    assert ts_params == {"symbol": "AAA", "min_ingest_ts": 500}
    assert rows_params == {"symbol": "AAA", "ts_list": [3000, 2000, 1000]}
    assert "ORDER BY ingest_ts" in rows_sql


def test_fetch_recent_valid_with_no_history_returns_empty_without_second_query():
    client = FakeClient([[]])
    poller = make_poller(client=client)

    assert poller.fetch_recent_valid("AAA", 64) == []
    assert len(client.queries) == 1
    assert client.queries[0][1] == {"symbol": "AAA", "min_ingest_ts": 0}


def test_fetch_recent_valid_halves_the_limit_on_memory_error_then_succeeds():
    memory_error = RuntimeError("DB::Exception: MEMORY_LIMIT_EXCEEDED while reading")
    client = FakeClient([memory_error, [(2000,)], [raw_row("AAA", 2000)]])
    poller = make_poller(client=client)

    rows = poller.fetch_recent_valid("AAA", 64)

    assert [r.ingest_ts for r in rows] == [2000]
    assert "LIMIT 64" in client.queries[0][0]
    assert "LIMIT 32" in client.queries[1][0]
    assert poller.connected is True


def test_fetch_recent_valid_gives_up_at_the_floor_limit_of_eight(clock):
    memory_error = RuntimeError("MEMORY_LIMIT_EXCEEDED")
    client = FakeClient([memory_error, memory_error, memory_error])
    poller = make_poller(client=client)

    with pytest.raises(ConnectionError, match="CH replay failed: MEMORY_LIMIT_EXCEEDED"):
        poller.fetch_recent_valid("AAA", 20)

    limits = [sql.split("LIMIT ")[1].split()[0] for sql, _ in client.queries]
    assert limits == ["20", "10", "8"]
    assert poller.connected is False
    assert poller.retry_count == 1
    assert poller.last_error == "MEMORY_LIMIT_EXCEEDED"


def test_fetch_recent_valid_does_not_retry_other_errors(clock):
    client = FakeClient([RuntimeError("table missing")])
    poller = make_poller(client=client)

    with pytest.raises(ConnectionError, match="CH replay failed: table missing") as excinfo:
        poller.fetch_recent_valid("AAA", 64)

    assert len(client.queries) == 1
    assert isinstance(excinfo.value.__cause__, RuntimeError)
    assert poller.connected is False
    assert poller.last_error == "table missing"


def test_fetch_recent_valid_error_in_row_query_registers_disconnect(clock):
    client = FakeClient([[(1000,)], RuntimeError("rows failed")])
    poller = make_poller(client=client)

    with pytest.raises(ConnectionError, match="CH replay failed: rows failed"):
        poller.fetch_recent_valid("AAA", 64)

    assert poller.connected is False
    assert poller.retry_count == 1


def test_fetch_recent_valid_below_floor_limit_never_queries_and_disconnects(clock):
    client = FakeClient()
    poller = make_poller(client=client)

    with pytest.raises(ConnectionError, match="no cursors executed"):
        poller.fetch_recent_valid("AAA", 7)

    assert client.queries == []
    assert poller.connected is False
    assert poller.retry_count == 1


def test_try_reconnect_raises_after_max_retries():
    poller = make_poller(client=None, max_retries=3)
    poller._retry_count = 3
    poller._last_error = "refused"

    with pytest.raises(RuntimeError, match="after 3 attempts: refused"):
        poller.try_reconnect()


def test_try_reconnect_waits_while_backoff_is_pending(monkeypatch, clock):
    attempts: list[dict] = []
    monkeypatch.setattr("clickhouse_connect.get_client", lambda **kw: attempts.append(kw))
    poller = make_poller(client=None)
    poller._next_retry_at = clock.now + 5

    assert poller.try_reconnect() is False
    assert attempts == []
    assert poller.retry_count == 0


def test_try_reconnect_success_connects_and_clears_backoff(monkeypatch, clock):
    client = FakeClient()
    monkeypatch.setattr("clickhouse_connect.get_client", lambda **kw: client)
    poller = make_poller(client=None)
    poller._retry_count = 2
    poller._next_retry_at = clock.now - 1

    assert poller.try_reconnect() is True
    assert poller._client is client
    assert poller.retry_count == 0
    assert poller.remaining_backoff_seconds() == 0.0


def test_try_reconnect_failure_schedules_exponential_backoff(monkeypatch, clock):
    def refuse(**kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr("clickhouse_connect.get_client", refuse)
    poller = make_poller(client=None)

    assert poller.try_reconnect() is False
    assert poller.retry_count == 1
    assert poller.last_error == "connection refused"
    assert poller.connected is False
    assert poller.remaining_backoff_seconds() == 2

    clock.now += 2
    assert poller.try_reconnect() is False
    assert poller.retry_count == 2
    assert poller.remaining_backoff_seconds() == 4


@pytest.mark.parametrize(
    ("retries", "expected"),
    [(0, 1), (1, 2), (3, 8), (4, 16), (5, 30), (12, 30)],
)
def test_backoff_doubles_and_caps_at_thirty_seconds(retries, expected):
    poller = make_poller(client=None)
    poller._retry_count = retries

    assert poller.get_backoff_seconds() == expected


def test_remaining_backoff_counts_down_and_floors_at_zero(clock):
    poller = make_poller(client=None)
    poller._next_retry_at = clock.now + 10

    assert poller.remaining_backoff_seconds() == 10
    clock.now += 4
    assert poller.remaining_backoff_seconds() == 6
    clock.now += 100
    assert poller.remaining_backoff_seconds() == 0.0


def test_to_row_view_maps_columns_and_coerces_timestamp_to_int():
    view = _to_row_view(("SYM", "12345", [1, 2], [3], [4], [5, 6], 99, 8))

    assert view == RowView(
        symbol="SYM",
        ingest_ts=12345,
        bids_price=[1, 2],
        asks_price=[3],
        bids_vol=[4],
        asks_vol=[5, 6],
        price_scaled=99,
        volume=8,
    )
    assert isinstance(view.ingest_ts, int)
