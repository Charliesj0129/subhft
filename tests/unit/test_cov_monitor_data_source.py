"""SHM discovery, hybrid backfill/reconnect and delegation paths of the monitor data sources."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hft_platform.ipc.shm_snapshot import _symbol_hash
from hft_platform.monitor import _data_source as ds
from hft_platform.monitor._data_source import (
    CHDataSource,
    HybridDataSource,
    RedisHybridSource,
    ShmDataSource,
    _snapshot_to_row_view,
)
from hft_platform.monitor._types import RowView

LOB = (2_100_000, 2_105_000, 0, 0, 0, 0, 100, 200)


def _row(symbol: str, ingest_ts: int) -> RowView:
    return RowView(
        symbol=symbol,
        ingest_ts=ingest_ts,
        bids_price=[1],
        asks_price=[2],
        bids_vol=[3],
        asks_vol=[4],
        price_scaled=0,
        volume=0,
    )


def _snap(symbol: str, version: int = 1, ts_ns: int = 1_000, lob=LOB) -> SimpleNamespace:
    return SimpleNamespace(symbol_hash=_symbol_hash(symbol), version=version, ts_ns=ts_ns, lob_fields=lob)


class _FakeReader:
    def __init__(self, slots: dict[int, object], max_symbols: int = 4) -> None:
        self.slots = slots
        self.max_symbols = max_symbols
        self.reads: list[int] = []

    def read_slot(self, index: int):
        self.reads.append(index)
        return self.slots.get(index)


def _shm(symbols=("A", "B"), reader=None, mapping=None) -> ShmDataSource:
    source = ShmDataSource.__new__(ShmDataSource)
    source._reader = reader
    source._shm_name = "test_shm"
    source._max_symbols = 4
    source._symbols = symbols
    source._symbol_to_slot = dict(mapping or {})
    source._slot_versions = {}
    source._rows_by_symbol = {s: [] for s in symbols}
    source._connected = reader is not None
    source._retry_count = 0
    source._last_error = ""
    source._next_retry_at = 0.0
    return source


class _Source:
    def __init__(self, **attrs) -> None:
        self.connected = attrs.pop("connected", True)
        self.retry_count = attrs.pop("retry_count", 0)
        self.last_error = attrs.pop("last_error", "")
        self.backoff = attrs.pop("backoff", 0.0)
        self.poll_result: dict[str, list[RowView]] = {}
        self.poll_error: Exception | None = None
        self.connect_error: Exception | None = None
        self.reconnect_result = True
        self.reconnect_error: Exception | None = None
        self.recent: list[RowView] = []
        self.poll_calls: list[dict[str, int]] = []
        self.recent_calls: list[tuple] = []
        self.connect_calls = 0
        self.reconnect_calls = 0
        for key, value in attrs.items():
            setattr(self, key, value)

    def connect(self) -> None:
        self.connect_calls += 1
        if self.connect_error is not None:
            raise self.connect_error

    def poll(self, cursors):
        self.poll_calls.append(dict(cursors))
        if self.poll_error is not None:
            raise self.poll_error
        return self.poll_result

    def fetch_recent_valid(self, symbol, limit, min_ingest_ts=0):
        self.recent_calls.append((symbol, limit, min_ingest_ts))
        return self.recent

    def try_reconnect(self) -> bool:
        self.reconnect_calls += 1
        if self.reconnect_error is not None:
            raise self.reconnect_error
        return self.reconnect_result

    def remaining_backoff_seconds(self) -> float:
        return self.backoff


@pytest.fixture
def clock(monkeypatch):
    state = {"ns": 10_000_000_000_000, "s": 500.0}
    monkeypatch.setattr(
        ds,
        "time",
        SimpleNamespace(monotonic_ns=lambda: state["ns"], monotonic=lambda: state["s"]),
    )
    return state


def test_ch_source_delegates_every_call_to_poller():
    poller = _Source(connected=False, retry_count=3, last_error="down", backoff=4.5)
    poller.poll_result = {"A": [_row("A", 5)]}
    poller.recent = [_row("A", 4)]
    source = CHDataSource(poller)

    source.connect()

    assert source.poll({"A": 1}) is poller.poll_result
    assert source.fetch_recent_valid("A", 10, min_ingest_ts=2) is poller.recent
    assert source.try_reconnect() is True
    assert (source.connected, source.retry_count, source.last_error) == (False, 3, "down")
    assert source.remaining_backoff_seconds() == 4.5
    assert poller.poll_calls == [{"A": 1}]
    assert poller.recent_calls == [("A", 10, 2)]
    assert poller.connect_calls == 1


@pytest.mark.parametrize(("attrs", "expected"), [({}, False), ({"heartbeat_stale": True}, True)])
def test_ch_source_heartbeat_stale_reads_poller_attribute_when_present(attrs, expected):
    assert CHDataSource(_Source(**attrs)).heartbeat_stale is expected


def test_shm_poll_gives_up_on_symbols_that_cannot_be_discovered():
    reader = _FakeReader({0: _snap("A"), 1: _snap("C")}, max_symbols=3)
    source = _shm(("A", "B"), reader, mapping={"A": 0})

    rows = source.poll({"A": 0, "B": 0})

    assert [r.ingest_ts for r in rows["A"]] == [1_000]
    assert rows["B"] == []
    assert "B" not in source._symbol_to_slot
    assert reader.reads == [0, 1, 2]


def test_shm_poll_discovers_symbol_that_appears_after_startup():
    reader = _FakeReader({0: _snap("A"), 2: _snap("B", version=7, ts_ns=2_000)}, max_symbols=3)
    source = _shm(("A", "B"), reader, mapping={"A": 0})

    rows = source.poll({"A": 0, "B": 0})

    assert source._symbol_to_slot == {"A": 0, "B": 2}
    assert [r.ingest_ts for r in rows["B"]] == [2_000]
    assert source._slot_versions[2] == 7


def test_shm_discovery_skips_already_occupied_slots():
    reader = _FakeReader({0: _snap("B"), 1: _snap("B")}, max_symbols=3)
    source = _shm(("A", "B"), reader, mapping={"A": 0})

    source._try_discover_slot("B")

    assert reader.reads == [1]
    assert source._symbol_to_slot == {"A": 0, "B": 1}


def test_shm_discovery_without_reader_is_a_noop():
    source = _shm(("A",), reader=None)

    source._try_discover_slot("A")

    assert source._symbol_to_slot == {}


def test_shm_poll_does_not_collect_rows_for_unsubscribed_symbols():
    reader = _FakeReader({0: _snap("Z")})
    source = _shm(("A",), reader, mapping={"Z": 0})

    rows = source.poll({"Z": 0})

    assert rows == {"A": []}


def test_shm_poll_drops_mapping_when_slot_now_holds_another_symbol():
    reader = _FakeReader({0: _snap("OTHER")})
    source = _shm(("A",), reader, mapping={"A": 0})
    source._slot_versions[0] = 3

    rows = source.poll({"A": 0})

    assert rows == {"A": []}
    assert source._symbol_to_slot == {}
    assert source._slot_versions == {}


def test_shm_poll_skips_unchanged_version_and_stale_timestamps():
    reader = _FakeReader({0: _snap("A", version=4, ts_ns=100)})
    source = _shm(("A",), reader, mapping={"A": 0})

    first = source.poll({"A": 500})
    assert first == {"A": []}
    assert source._slot_versions[0] == 4

    reader.slots[0] = _snap("A", version=4, ts_ns=900)
    assert source.poll({"A": 500}) == {"A": []}

    reader.slots[0] = _snap("A", version=5, ts_ns=900)
    rows = source.poll({"A": 500})

    assert [(r.symbol, r.ingest_ts) for r in rows["A"]] == [("A", 900)]


def test_shm_source_never_reports_stale_heartbeat_and_cannot_replay():
    source = _shm(("A",), _FakeReader({}))

    assert source.heartbeat_stale is False
    with pytest.raises(NotImplementedError, match="historical replay"):
        source.fetch_recent_valid("A", 5)


@pytest.mark.parametrize(
    ("lob", "bid", "ask", "bid_qty", "ask_qty"),
    [
        ((), 0, 0, 0, 0),
        ((2_100_000,), 210_000_000, 0, 0, 0),
        ((2_100_000, 2_105_000), 210_000_000, 210_500_000, 0, 0),
        (LOB[:7], 210_000_000, 210_500_000, 100, 0),
        (LOB, 210_000_000, 210_500_000, 100, 200),
    ],
)
def test_snapshot_to_row_view_rescales_platform_prices_to_clickhouse_scale(lob, bid, ask, bid_qty, ask_qty):
    row = _snapshot_to_row_view("A", _snap("A", ts_ns=77, lob=lob))

    assert row == RowView(
        symbol="A",
        ingest_ts=77,
        bids_price=[bid],
        asks_price=[ask],
        bids_vol=[bid_qty],
        asks_vol=[ask_qty],
        price_scaled=bid,
        volume=0,
    )


def _hybrid(shm_ok=True, ch_ok=True, backfill_interval_s=30.0):
    shm = _Source(connected=shm_ok)
    ch = _Source()
    source = HybridDataSource(shm, ch, backfill_interval_s=backfill_interval_s)
    source._ch_ok = ch_ok
    source._update_mode_label()
    return source, shm, ch


def test_hybrid_connect_marks_ch_available_and_labels_mode():
    shm = _Source(connected=True)
    ch = _Source()
    source = HybridDataSource(shm, ch)

    source.connect()

    assert (source.connected, source.mode_label) == (True, "SHM+CH")
    assert ch.connect_calls == 1


def test_hybrid_connect_survives_ch_failure(module_log_sink):
    events = module_log_sink(ds)
    shm = _Source(connected=True)
    ch = _Source()
    ch.connect_error = RuntimeError("ch down")
    source = HybridDataSource(shm, ch)

    source.connect()

    assert source._ch_ok is False
    assert source.mode_label == "SHM"
    assert [e["error"] for e in events if e["event"] == "hybrid_ch_connect_failed"] == ["ch down"]


@pytest.mark.parametrize(
    ("shm_ok", "ch_ok", "label"),
    [(True, True, "SHM+CH"), (True, False, "SHM"), (False, True, "CH"), (False, False, "--")],
)
def test_hybrid_mode_label_and_connected(shm_ok, ch_ok, label):
    source, _, _ = _hybrid(shm_ok, ch_ok)

    assert source.mode_label == label
    assert source.connected is (shm_ok or ch_ok)


def test_hybrid_backfill_requires_clickhouse():
    source, _, ch = _hybrid(ch_ok=False)
    result = {"A": [_row("A", 1)]}

    source._maybe_backfill(result, {"A": 0})

    assert ch.poll_calls == []
    assert source._last_backfill_ns == 0


def test_hybrid_backfill_respects_interval(clock):
    source, _, ch = _hybrid(backfill_interval_s=30.0)
    source._last_backfill_ns = clock["ns"] - 29_999_999_999

    source._maybe_backfill({}, {"A": 0})

    assert ch.poll_calls == []
    assert source._last_backfill_ns == clock["ns"] - 29_999_999_999


def test_hybrid_backfill_merges_ch_rows_into_shm_result(clock):
    source, _, ch = _hybrid(backfill_interval_s=30.0)
    ch.poll_result = {"A": [_row("A", 2)], "B": [_row("B", 3)], "C": []}
    existing = [_row("A", 1)]
    result = {"A": existing}

    source._maybe_backfill(result, {"A": 0, "B": 0, "C": 0})

    assert result["A"] is existing
    assert [r.ingest_ts for r in result["A"]] == [1, 2]
    assert [r.ingest_ts for r in result["B"]] == [3]
    assert "C" not in result
    assert ch.poll_calls == [{"A": 0, "B": 0, "C": 0}]
    assert source._last_backfill_ns == clock["ns"]


def test_hybrid_backfill_failure_is_logged_and_still_throttled(clock, module_log_sink):
    events = module_log_sink(ds)
    source, _, ch = _hybrid()
    ch.poll_error = RuntimeError("ch slow")
    result = {"A": [_row("A", 1)]}

    source._maybe_backfill(result, {"A": 0})

    assert [e["error"] for e in events if e["event"] == "hybrid_backfill_failed"] == ["ch slow"]
    assert len(result["A"]) == 1
    assert source._last_backfill_ns == clock["ns"]


def test_hybrid_poll_serves_shm_rows_with_backfill(clock):
    source, shm, ch = _hybrid()
    shm.poll_result = {"A": [_row("A", 1)]}
    ch.poll_result = {"A": [_row("A", 0)]}

    result = source.poll({"A": 0})

    assert result is shm.poll_result
    assert [r.ingest_ts for r in result["A"]] == [1, 0]


def test_hybrid_poll_falls_back_to_clickhouse_when_shm_fails(clock):
    source, shm, ch = _hybrid()
    shm.poll_error = OSError("segment gone")
    ch.poll_result = {"A": [_row("A", 9)]}

    result = source.poll({"A": 0})

    assert result is ch.poll_result
    assert source._shm_ok is False
    assert source.mode_label == "CH"


def test_hybrid_poll_returns_empty_when_nothing_is_available():
    source, _, ch = _hybrid(shm_ok=False, ch_ok=False)

    assert source.poll({"A": 0}) == {}
    assert ch.poll_calls == []


def test_hybrid_fetch_recent_valid_uses_clickhouse_only():
    source, _, ch = _hybrid()
    ch.recent = [_row("A", 3)]

    assert source.fetch_recent_valid("A", 7, min_ingest_ts=2) is ch.recent
    assert ch.recent_calls == [("A", 7, 2)]

    source._ch_ok = False
    assert source.fetch_recent_valid("A", 7) == []


def test_hybrid_try_reconnect_is_noop_while_clickhouse_is_up():
    source, _, ch = _hybrid()

    assert source.try_reconnect() is True
    assert ch.reconnect_calls == 0


def test_hybrid_try_reconnect_restores_clickhouse_and_label():
    source, _, ch = _hybrid(shm_ok=True, ch_ok=False)

    assert source.try_reconnect() is True

    assert source._ch_ok is True
    assert source.mode_label == "SHM+CH"
    assert ch.reconnect_calls == 1


def test_hybrid_try_reconnect_failure_keeps_degraded_mode():
    source, _, ch = _hybrid(shm_ok=True, ch_ok=False)
    ch.reconnect_result = False

    assert source.try_reconnect() is False

    assert source._ch_ok is False
    assert source.mode_label == "SHM"


def test_hybrid_try_reconnect_propagates_retry_exhaustion():
    source, _, ch = _hybrid(ch_ok=False)
    ch.reconnect_error = RuntimeError("gave up after 20 attempts")

    with pytest.raises(RuntimeError, match="gave up"):
        source.try_reconnect()


def test_hybrid_delegates_ch_status_and_never_reports_stale_heartbeat():
    shm = _Source()
    ch = _Source(retry_count=2, last_error="slow", backoff=1.5)
    source = HybridDataSource(shm, ch)

    assert (source.retry_count, source.last_error, source.remaining_backoff_seconds()) == (2, "slow", 1.5)
    assert source.heartbeat_stale is False


def _redis_hybrid(redis_ok=True, ch_ok=True, backfill_interval_s=30.0, **redis_attrs):
    redis = _Source(**redis_attrs)
    ch = _Source()
    source = RedisHybridSource(redis, ch, backfill_interval_s=backfill_interval_s)
    source._redis_ok = redis_ok
    source._ch_ok = ch_ok
    source._update_mode_label()
    return source, redis, ch


@pytest.mark.parametrize(
    ("redis_ok", "ch_ok", "label"),
    [(True, True, "REDIS+CH"), (True, False, "REDIS"), (False, True, "CH"), (False, False, "--")],
)
def test_redis_hybrid_mode_label_and_connected(redis_ok, ch_ok, label):
    source, _, _ = _redis_hybrid(redis_ok, ch_ok)

    assert source.mode_label == label
    assert source.connected is (redis_ok or ch_ok)


def test_redis_hybrid_connect_reports_each_backend_failure_independently(module_log_sink):
    events = module_log_sink(ds)
    redis = _Source()
    ch = _Source()
    redis.connect_error = OSError("no redis")
    source = RedisHybridSource(redis, ch)

    source.connect()

    assert (source._redis_ok, source._ch_ok, source.mode_label) == (False, True, "CH")
    assert [e["error"] for e in events if e["event"] == "redis_hybrid_redis_connect_failed"] == ["no redis"]


def test_redis_hybrid_backfill_requires_clickhouse():
    source, _, ch = _redis_hybrid(ch_ok=False)

    source._maybe_backfill({}, {"A": 0})

    assert ch.poll_calls == []


def test_redis_hybrid_backfill_respects_interval(clock):
    source, _, ch = _redis_hybrid(backfill_interval_s=10.0)
    source._last_backfill_ns = clock["ns"] - 9_999_999_999

    source._maybe_backfill({}, {"A": 0})

    assert ch.poll_calls == []


def test_redis_hybrid_backfill_merges_ch_rows(clock):
    source, _, ch = _redis_hybrid()
    ch.poll_result = {"A": [_row("A", 2)], "B": [_row("B", 3)], "C": []}
    existing = [_row("A", 1)]
    result = {"A": existing}

    source._maybe_backfill(result, {"A": 0, "B": 0, "C": 0})

    assert [r.ingest_ts for r in result["A"]] == [1, 2]
    assert [r.ingest_ts for r in result["B"]] == [3]
    assert "C" not in result
    assert source._last_backfill_ns == clock["ns"]


def test_redis_hybrid_backfill_failure_is_logged(clock, module_log_sink):
    events = module_log_sink(ds)
    source, _, ch = _redis_hybrid()
    ch.poll_error = RuntimeError("ch slow")

    source._maybe_backfill({}, {"A": 0})

    assert [e["error"] for e in events if e["event"] == "hybrid_backfill_failed"] == ["ch slow"]
    assert source._last_backfill_ns == clock["ns"]


def test_redis_hybrid_poll_prefers_redis_then_falls_back_to_clickhouse(clock):
    source, redis, ch = _redis_hybrid()
    redis.poll_result = {"A": [_row("A", 1)]}
    ch.poll_result = {"A": [_row("A", 0)]}

    first = source.poll({"A": 0})

    assert first is redis.poll_result
    assert [r.ingest_ts for r in first["A"]] == [1, 0]

    redis.poll_error = ConnectionError("redis gone")
    second = source.poll({"A": 0})

    assert second is ch.poll_result
    assert source._redis_ok is False
    assert source.mode_label == "CH"


def test_redis_hybrid_poll_returns_empty_when_nothing_is_available():
    source, _, _ = _redis_hybrid(redis_ok=False, ch_ok=False)

    assert source.poll({"A": 0}) == {}


def test_redis_hybrid_fetch_recent_valid_prefers_clickhouse_then_redis_then_empty():
    source, redis, ch = _redis_hybrid()
    ch.recent = [_row("A", 1)]
    redis.recent = [_row("A", 2)]

    assert source.fetch_recent_valid("A", 5, min_ingest_ts=1) is ch.recent
    assert ch.recent_calls == [("A", 5, 1)]

    source._ch_ok = False
    assert source.fetch_recent_valid("A", 5, min_ingest_ts=1) is redis.recent
    assert redis.recent_calls == [("A", 5, 1)]

    source._redis_ok = False
    assert source.fetch_recent_valid("A", 5) == []


def test_redis_hybrid_try_reconnect_skips_healthy_redis_and_reconnects_clickhouse():
    source, redis, ch = _redis_hybrid(redis_ok=True, ch_ok=False)

    assert source.try_reconnect() is True

    assert redis.connect_calls == 0
    assert ch.reconnect_calls == 1
    assert source.mode_label == "REDIS+CH"


def test_redis_hybrid_try_reconnect_restores_redis_and_swallows_its_failure():
    source, redis, ch = _redis_hybrid(redis_ok=False, ch_ok=True)

    assert source.try_reconnect() is True
    assert source._redis_ok is True
    assert source.mode_label == "REDIS+CH"

    source._redis_ok = False
    redis.connect_error = OSError("still down")

    assert source.try_reconnect() is True
    assert source._redis_ok is False
    assert ch.reconnect_calls == 0


def test_redis_hybrid_try_reconnect_reports_failure_when_both_down():
    source, redis, ch = _redis_hybrid(redis_ok=False, ch_ok=False)
    redis.connect_error = OSError("redis down")
    ch.reconnect_result = False

    assert source.try_reconnect() is False

    assert (source._redis_ok, source._ch_ok) == (False, False)
    assert source.mode_label == "--"


def test_redis_hybrid_try_reconnect_propagates_clickhouse_retry_exhaustion():
    source, _, ch = _redis_hybrid(redis_ok=True, ch_ok=False)
    ch.reconnect_error = RuntimeError("gave up")

    with pytest.raises(RuntimeError, match="gave up"):
        source.try_reconnect()


def test_redis_hybrid_status_properties_and_heartbeat():
    source, redis, ch = _redis_hybrid(heartbeat_stale=True)
    ch.retry_count = 4
    ch.last_error = "slow"
    ch.backoff = 2.5

    assert (source.retry_count, source.last_error, source.remaining_backoff_seconds()) == (4, "slow", 2.5)
    assert source.heartbeat_stale is True

    redis.heartbeat_stale = False
    assert source.heartbeat_stale is False


def test_redis_hybrid_heartbeat_defaults_to_fresh_when_poller_lacks_the_flag():
    source, _, _ = _redis_hybrid()

    assert source.heartbeat_stale is False
