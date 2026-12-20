"""Coverage tests for the report collector: client factory, validators, alias failure, cross-day queries."""

from __future__ import annotations

import re
import sys
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from hft_platform.reports import collector
from hft_platform.reports.collector import DataCollector, _get_large_trade_threshold, _validate_date, _validate_symbol

CH = 1_000_000


class _RecordingLog:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict[str, object]]] = []

    def __getattr__(self, level: str):
        def _record(event: str, **fields: object) -> None:
            self.events.append((level, event, fields))

        return _record


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> _RecordingLog:
    recorder = _RecordingLog()
    monkeypatch.setattr(collector, "log", recorder)
    return recorder


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in ("HFT_CLICKHOUSE_USER", "CLICKHOUSE_USER", "HFT_CLICKHOUSE_PASSWORD", "CLICKHOUSE_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr(collector, "time", SimpleNamespace(sleep=recorded.append))
    return recorded


class _ConnectClient:
    def __init__(self, failures: list[Exception]) -> None:
        self.failures = failures
        self.queries: list[tuple[str, dict[str, object]]] = []

    def query(self, sql: str, **kwargs: object) -> SimpleNamespace:
        self.queries.append((sql, kwargs))
        if self.failures:
            raise self.failures.pop(0)
        return SimpleNamespace(result_rows=[("row", len(self.queries))])


def _install_connect(
    monkeypatch: pytest.MonkeyPatch, failures: list[Exception] | None = None
) -> tuple[dict[str, object], _ConnectClient]:
    client = _ConnectClient(list(failures or []))
    seen: dict[str, object] = {}

    def _get_client(**kwargs: object) -> _ConnectClient:
        seen.update(kwargs)
        return client

    monkeypatch.setitem(sys.modules, "clickhouse_connect", SimpleNamespace(get_client=_get_client))
    return seen, client


class _NativeClient:
    instances: list[_NativeClient] = []

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.calls: list[tuple[str, object]] = []
        self.failures: list[Exception] = []
        _NativeClient.instances.append(self)

    def execute(self, sql: str, params: object) -> list[tuple[object, ...]]:
        self.calls.append((sql, params))
        if self.failures:
            raise self.failures.pop(0)
        return [("native", len(self.calls))]


def _install_native(monkeypatch: pytest.MonkeyPatch) -> None:
    _NativeClient.instances = []
    monkeypatch.setitem(sys.modules, "clickhouse_connect", None)
    monkeypatch.setitem(sys.modules, "clickhouse_driver", SimpleNamespace(Client=_NativeClient))


def test_connect_client_is_built_with_credentials_timeouts_and_logged(
    clean_env: pytest.MonkeyPatch, log: _RecordingLog
) -> None:
    clean_env.setenv("HFT_CLICKHOUSE_USER", "test-user")
    clean_env.setenv("HFT_CLICKHOUSE_PASSWORD", "test-pass")
    seen, _ = _install_connect(clean_env)

    collector._make_execute("ch-host")

    assert seen == {
        "host": "ch-host",
        "username": "test-user",
        "connect_timeout": 10,
        "send_receive_timeout": 60,
        "password": "test-pass",
    }
    assert ("info", "DataCollector using clickhouse_connect", {"host": "ch-host"}) in log.events


def test_connect_client_without_password_omits_the_password_and_uses_fallback_env(
    clean_env: pytest.MonkeyPatch,
) -> None:
    clean_env.setenv("CLICKHOUSE_USER", "fallback-user")
    seen, _ = _install_connect(clean_env)

    collector._make_execute("h")

    assert seen["username"] == "fallback-user"
    assert "password" not in seen


def test_connect_client_defaults_to_the_default_user(clean_env: pytest.MonkeyPatch) -> None:
    seen, _ = _install_connect(clean_env)

    collector._make_execute("h")

    assert seen["username"] == "default"


def test_connect_exec_rewrites_named_params_and_returns_rows(clean_env: pytest.MonkeyPatch) -> None:
    _, client = _install_connect(clean_env)
    execute = collector._make_execute("h")

    rows = execute("SELECT 1 WHERE a = %(a)s AND b = %(b)s", {"a": "x", "b": "y"})

    assert rows == [("row", 1)]
    assert client.queries == [
        ("SELECT 1 WHERE a = {a:String} AND b = {b:String}", {"parameters": {"a": "x", "b": "y"}})
    ]


@pytest.mark.parametrize("params", [None, {}])
def test_connect_exec_without_params_sends_plain_sql(clean_env: pytest.MonkeyPatch, params: object) -> None:
    _, client = _install_connect(clean_env)
    execute = collector._make_execute("h")

    assert execute("SELECT 2 %(untouched)s", params) == [("row", 1)]
    assert client.queries == [("SELECT 2 %(untouched)s", {})]


def test_connect_exec_retries_one_transient_failure_after_backoff(
    clean_env: pytest.MonkeyPatch, sleeps: list[float], log: _RecordingLog
) -> None:
    _, client = _install_connect(clean_env, failures=[TimeoutError("read timeout")])
    execute = collector._make_execute("h")

    assert execute("SELECT 3", None) == [("row", 2)]
    assert sleeps == [2.0]
    assert len(client.queries) == 2
    assert ("warning", "ch_query_transient_error", {"attempt": 0, "error": "read timeout"}) in log.events


def test_connect_exec_does_not_retry_a_permanent_failure(clean_env: pytest.MonkeyPatch, sleeps: list[float]) -> None:
    _, client = _install_connect(clean_env, failures=[ValueError("syntax error")])
    execute = collector._make_execute("h")

    with pytest.raises(ValueError, match="syntax error"):
        execute("SELECT 4", None)

    assert sleeps == []
    assert len(client.queries) == 1


def test_native_driver_is_used_when_clickhouse_connect_is_missing(
    clean_env: pytest.MonkeyPatch, log: _RecordingLog
) -> None:
    clean_env.setenv("HFT_CLICKHOUSE_USER", "native-user")
    clean_env.setenv("HFT_CLICKHOUSE_PASSWORD", "native-pass")
    _install_native(clean_env)

    execute = collector._make_execute("native-host")

    (client,) = _NativeClient.instances
    assert client.kwargs == {
        "host": "native-host",
        "user": "native-user",
        "password": "native-pass",
        "connect_timeout": 10,
        "send_receive_timeout": 60,
    }
    assert ("info", "DataCollector using clickhouse_driver", {"host": "native-host"}) in log.events
    assert execute("SELECT %(s)s", {"s": "x"}) == [("native", 1)]
    assert client.calls == [("SELECT %(s)s", {"s": "x"})]


def test_native_driver_defaults_to_empty_password_and_default_user(clean_env: pytest.MonkeyPatch) -> None:
    _install_native(clean_env)

    collector._make_execute("h")

    assert _NativeClient.instances[0].kwargs["user"] == "default"
    assert _NativeClient.instances[0].kwargs["password"] == ""


def test_native_exec_retries_a_connection_reset_once(clean_env: pytest.MonkeyPatch, sleeps: list[float]) -> None:
    _install_native(clean_env)
    execute = collector._make_execute("h")
    _NativeClient.instances[0].failures.append(ConnectionResetError("connection reset by peer"))

    assert execute("SELECT 5", None) == [("native", 2)]
    assert sleeps == [2.0]


def test_data_collector_builds_its_executor_from_the_host_argument(monkeypatch: pytest.MonkeyPatch) -> None:
    hosts: list[str] = []
    monkeypatch.setattr(collector, "_make_execute", lambda host: hosts.append(host) or (lambda sql, params: []))

    DataCollector("explicit-host")

    assert hosts == ["explicit-host"]


@pytest.mark.parametrize(
    ("symbol", "expected"),
    [
        ("TXF", 10),
        ("TMF", 30),
        ("MXF", 30),
        ("2330", 100),
        ("TMFE6", 30),
        ("MXFD6", 30),
        ("TXFE6", 10),
        ("XYZ12", 10),
        ("AB", 10),
        ("ABCD", 10),
        ("", 10),
    ],
)
def test_large_trade_threshold_resolves_exact_and_root_matches(symbol: str, expected: int) -> None:
    assert _get_large_trade_threshold(symbol) == expected


@pytest.mark.parametrize("symbol", ["", "bad;sym", "a b", "x" * 21, "TXF-1"])
def test_validate_symbol_rejects_malformed_symbols(symbol: str) -> None:
    with pytest.raises(ValueError, match="Invalid symbol"):
        _validate_symbol(symbol)


@pytest.mark.parametrize("symbol", ["TXFD6", "2330", "a" * 20])
def test_validate_symbol_accepts_well_formed_symbols(symbol: str) -> None:
    assert _validate_symbol(symbol) == symbol


@pytest.mark.parametrize("value", ["2026/03/27", "26-3-7", "", "2026-03-27 ", "2026-03-27; DROP"])
def test_validate_date_rejects_malformed_dates(value: str) -> None:
    with pytest.raises(ValueError, match="Invalid date"):
        _validate_date(value)


def test_validate_date_accepts_iso_dates() -> None:
    assert _validate_date("2026-03-27") == "2026-03-27"


class _Executor:
    def __init__(self, rows: list[tuple[object, ...]] | Exception | None = None) -> None:
        self.rows = rows if rows is not None else []
        self.calls: list[tuple[str, dict[str, object] | None]] = []

    def __call__(self, sql: str, params: dict[str, object] | None = None) -> list[tuple[object, ...]]:
        self.calls.append((sql, params))
        if isinstance(self.rows, Exception):
            raise self.rows
        return self.rows


def _collector(monkeypatch: pytest.MonkeyPatch, executor: _Executor) -> DataCollector:
    monkeypatch.setattr(collector, "_make_execute", lambda host: executor)
    return DataCollector("h")


def test_resolving_an_empty_symbol_returns_it_without_querying(monkeypatch: pytest.MonkeyPatch) -> None:
    executor = _Executor()

    assert _collector(monkeypatch, executor)._resolve_alias("") == ""
    assert executor.calls == []


def test_alias_resolution_failure_falls_back_to_the_alias_and_is_cached(
    monkeypatch: pytest.MonkeyPatch, log: _RecordingLog
) -> None:
    executor = _Executor(RuntimeError("clickhouse down"))
    dc = _collector(monkeypatch, executor)

    assert dc._resolve_alias("TXFR1") == "TXFR1"
    assert dc._resolve_alias("TXFR1") == "TXFR1"

    assert len(executor.calls) == 1
    assert (
        "warning",
        "alias_resolution_failed",
        {"symbol": "TXFR1", "root": "TXF", "error": "clickhouse down"},
    ) in log.events


def test_alias_resolution_picks_the_heaviest_month_code(monkeypatch: pytest.MonkeyPatch) -> None:
    executor = _Executor([("TXFE6", 123)])
    dc = _collector(monkeypatch, executor)

    assert dc._resolve_alias("TXFR1") == "TXFE6"
    assert "^TXF[A-L][0-9]$" in executor.calls[0][0]


def _ohlcv_row() -> tuple[int, ...]:
    return (200_000 * CH, 200_500 * CH, 199_000 * CH, 201_000 * CH, 1_000, 500)


@pytest.mark.parametrize(
    ("price_pts", "prev_pts", "expected"),
    [
        (20_010, 20_000, "buy"),
        (20_000, 20_010, "sell"),
        (20_000, 20_000, "unknown"),
        (20_000, None, "unknown"),
        (20_000, 0, "unknown"),
    ],
    ids=["up", "down", "flat", "no-prev", "zero-prev"],
)
def test_large_trade_direction_follows_the_price_move_against_the_previous_tick(
    monkeypatch: pytest.MonkeyPatch, price_pts: int, prev_pts: int | None, expected: str
) -> None:
    prev = None if prev_pts is None else prev_pts * CH
    executor = _Executor([("2026-03-27 09:00:00.000", price_pts * CH, 35, prev)])

    trades = _collector(monkeypatch, executor)._query_large_trades("TMFE6", "1 = 1")

    assert len(trades) == 1
    assert (trades[0].price, trades[0].volume, trades[0].direction) == (price_pts * 10_000, 35, expected)
    assert "volume >= 30" in executor.calls[0][0]
    assert executor.calls[0][1] == {"symbol": "TMFE6"}


def test_large_trades_keep_query_order_with_mixed_directions(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        ("t1", 20_010 * CH, 12, 20_000 * CH),
        ("t2", 20_000 * CH, 14, 20_010 * CH),
        ("t3", 20_000 * CH, 16, 20_000 * CH),
    ]

    trades = _collector(monkeypatch, _Executor(rows))._query_large_trades("TXFE6", "1 = 1")

    assert [(t.ts, t.direction, t.volume) for t in trades] == [
        ("t1", "buy", 12),
        ("t2", "sell", 14),
        ("t3", "unknown", 16),
    ]


def _cross_day_row(day: str, total: int, up: int, dn: int) -> tuple[object, ...]:
    return (day, 20_000 * CH, 20_100 * CH, 19_900 * CH, 20_050 * CH, total, up, dn)


def _query_dates(sql: str) -> list[str]:
    return re.findall(r"'(\d{4}-\d{2}-\d{2})'\s+AS day", sql)


def test_cross_day_skips_weekends_when_choosing_previous_dates(monkeypatch: pytest.MonkeyPatch) -> None:
    executor = _Executor([])

    snapshots = _collector(monkeypatch, executor).collect_cross_day("TXFE6", "day", "2026-03-30")

    assert snapshots == []
    assert _query_dates(executor.calls[0][0]) == ["2026-03-27", "2026-03-26", "2026-03-25"]
    assert executor.calls[0][1] == {"symbol": "TXFE6"}


def test_cross_day_with_zero_lookback_returns_empty_without_querying(monkeypatch: pytest.MonkeyPatch) -> None:
    executor = _Executor([_cross_day_row("2026-03-26", 10, 6, 4)])

    assert _collector(monkeypatch, executor).collect_cross_day("TXFE6", "day", "2026-03-27", lookback_days=0) == []
    assert executor.calls == []


def test_cross_day_lookback_stops_after_thirty_calendar_days(monkeypatch: pytest.MonkeyPatch) -> None:
    executor = _Executor([])
    ref = date(2026, 3, 30)

    _collector(monkeypatch, executor).collect_cross_day("TXFE6", "day", "2026-03-30", lookback_days=100)

    queried = _query_dates(executor.calls[0][0])
    weekdays_in_window = sum(1 for n in range(1, 31) if (ref - timedelta(days=n)).weekday() < 5)
    assert len(queried) == weekdays_in_window == 20
    assert queried[0] == "2026-03-27"
    assert queried[-1] == "2026-03-02"


def test_cross_day_night_session_uses_the_night_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    executor = _Executor([])

    _collector(monkeypatch, executor).collect_cross_day("TXFE6", "night", "2026-03-27", lookback_days=1)

    assert "INTERVAL 14 HOUR" in executor.calls[0][0]
    assert "13:45:00" not in executor.calls[0][0]


def test_cross_day_skips_zero_volume_days_and_caps_ratio_when_no_downticks(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        _cross_day_row("2026-03-26", 0, 0, 0),
        _cross_day_row("2026-03-25", 100, 60, 40),
        _cross_day_row("2026-03-24", 50, 50, 0),
    ]

    snapshots = _collector(monkeypatch, _Executor(rows)).collect_cross_day("TXFE6", "day", "2026-03-27")

    assert [s.date for s in snapshots] == ["2026-03-25", "2026-03-24"]
    first, second = snapshots
    assert (first.ud_ratio, first.net_flow, first.volume) == (1.5, 20, 100)
    assert (second.ud_ratio, second.net_flow) == (99.0, 50)
    assert (first.open, first.high, first.low, first.close) == (
        20_000 * 10_000,
        20_100 * 10_000,
        19_900 * 10_000,
        20_050 * 10_000,
    )
    assert first.session == "day"
