"""The columnar governed read equals the row read: same rows, counts, evidence and refusals."""

from __future__ import annotations

import datetime as dt
import random
from typing import Any

import numpy as np
import pytest

pa = pytest.importorskip("pyarrow")

from research.backtest.rolled_series import SessionCalendar, load_roll_protocol
from research.data_pipeline import columnar, dedup, filter_session_rows, reader
from research.data_pipeline.reader import GovernedReader, ReaderError, rows_sha256

SCALE = reader.CK_PRICE_SCALE
SECOND = 1_000_000_000
MONDAY = dt.date(2026, 3, 16)
UTC_DAY = 86_400 * SECOND
CONTEXT_START = 1_773_619_200 * SECOND

_LISTS = ("bids_price", "asks_price", "bids_vol", "asks_vol")


class _Result:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.result_rows = rows


class RowClient:
    """Answers the window query with the stored rows inside the asked span, as ClickHouse orders them."""

    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.rows = sorted(rows, key=lambda r: (r[1], r[2]))
        self.settings: list[Any] = []

    def query(self, sql: str, parameters: dict[str, Any] | None = None, settings: Any = None) -> _Result:
        assert parameters is not None
        self.settings.append(settings)
        return _Result([r for r in self.rows if parameters["start_ns"] <= r[1] < parameters["end_ns"]])


class ArrowClient(RowClient):
    """The same answer as an Arrow table, split into several chunks as a stream would be."""

    def query_arrow(self, sql: str, parameters: dict[str, Any], settings: Any = None) -> Any:
        rows = self.query(sql, parameters, settings).result_rows
        types = {name: pa.list_(pa.int64()) for name in _LISTS} | {"type": pa.string(), "trade_direction": pa.int8()}
        schema = pa.schema([(name, types.get(name, pa.int64())) for name in reader.COLUMNS])
        parts = [rows[i : i + 700] for i in range(0, len(rows), 700)] or [[]]
        return pa.concat_tables(
            pa.table({name: [r[k] for r in part] for k, name in enumerate(reader.COLUMNS)}, schema=schema)
            for part in parts
        )


def _messy_rows(seed: int, n: int = 4_000) -> list[tuple[Any, ...]]:
    """Two UTC days: every depth 0-5, uneven sides, repeated deliveries, closed hours, a type no rule knows."""
    rng = random.Random(seed)
    rows: list[tuple[Any, ...]] = []
    ts = CONTEXT_START + rng.randrange(SECOND)
    previous: tuple[Any, ...] | None = None
    copies = 1
    for i in range(n):
        ts += rng.choice([0, 0, 100, 499_999, 500_000, SECOND, 40 * SECOND, 90 * SECOND])
        local = ts + rng.randrange(-5, 5_000)
        if i % 500 == 0:
            copies = rng.choice([1, 2, 4])
        roll = rng.random()
        if roll < 0.15 and previous is not None:
            row = (previous[0], ts, local, *previous[3:])
        elif roll < 0.55:
            books = [[rng.randrange(1, 4) * SCALE for _ in range(rng.choice([0, 1, 1, 2, 5, 5]))] for _ in range(2)]
            sizes = [[rng.randrange(1, 3) for _ in side] for side in books]
            row = ("BidAsk", ts, local, books[0], books[1], sizes[0], sizes[1], 0, 0, 0)
        elif roll < 0.98:
            row = (
                "Tick",
                ts,
                local,
                [],
                [],
                [],
                [],
                rng.randrange(1, 4) * SCALE,
                rng.randrange(1, 3),
                rng.choice([-1, 0, 1]),
            )
        else:
            row = ("Snapshot", ts, local, [SCALE], [], [1], [], -5, 2**62, -1)
        previous = row
        rows.extend([row] * (copies if row[0] == "Tick" else rng.choice([1, 1, 2])))
    return rows


@pytest.fixture(scope="module")
def calendar() -> SessionCalendar:
    return SessionCalendar("XTAI")


def _reader(client: Any, calendar: SessionCalendar) -> GovernedReader:
    return GovernedReader(client, calendar=calendar, protocol=load_roll_protocol())


@pytest.mark.parametrize("client_type", [RowClient, ArrowClient])
@pytest.mark.parametrize("seed", range(6))
def test_columnar_window_equals_row_window(seed: int, client_type: type, calendar: SessionCalendar) -> None:
    rows = _messy_rows(seed)
    span = rows[-1][1] - rows[0][1]
    start, end = rows[0][1] + span // 5, rows[-1][1] - span // 7
    expected = _reader(RowClient(rows), calendar).read_window("TMFC6", start, end)
    client = client_type(rows)

    got = _reader(client, calendar).read_window_columns("TMFC6", start, end)

    assert expected.rows and expected.tick_dedup.removed and expected.bidask_removed and expected.session_filtered
    assert tuple(got.rows()) == tuple(
        tuple(list(v) if isinstance(v, (list, tuple)) else v for v in r) for r in expected.rows
    )
    assert got.tick_dedup == expected.tick_dedup
    assert list(got.tick_dedup.keys_by_level) == list(expected.tick_dedup.keys_by_level)
    assert (
        reader.read_provenance(got, rows_out=len(got.kept), content_sha256=got.rows_sha256()) == expected.provenance()
    )
    assert client.settings == [reader.QUERY_SETTINGS]


@pytest.mark.parametrize("client_type", [RowClient, ArrowClient])
def test_columnar_window_without_rows_equals_the_row_window(client_type: type, calendar: SessionCalendar) -> None:
    window = ("TMFC6", CONTEXT_START, CONTEXT_START + UTC_DAY)
    expected = _reader(RowClient([]), calendar).read_window(*window)
    got = _reader(client_type([]), calendar).read_window_columns(*window)
    assert list(got.rows()) == []
    assert reader.read_provenance(got, rows_out=0, content_sha256=got.rows_sha256()) == expected.provenance()


@pytest.mark.parametrize(("symbol", "start", "end"), [("tmf", 0, 1), ("TMFC6", 5, 5), ("TMFC6", 6, 5)])
def test_columnar_window_refuses_what_the_row_window_refuses(
    symbol: str, start: int, end: int, calendar: SessionCalendar
) -> None:
    client = RowClient([])
    with pytest.raises(ReaderError):
        _reader(client, calendar).read_window_columns(symbol, start, end)
    assert client.settings == []


@pytest.mark.parametrize(
    "sessions", [None, frozenset(), frozenset({"2026-03-16"}), frozenset({"2026-03-13", "2026-03-17"})]
)
def test_session_mask_equals_the_row_rule_at_every_minute_boundary(sessions: frozenset[str] | None) -> None:
    minutes = np.arange(CONTEXT_START - 3 * UTC_DAY, CONTEXT_START + 3 * UTC_DAY, 60 * SECOND, dtype=np.int64)
    ts = np.concatenate([minutes - 1, minutes, minutes + 1])
    kept, _ = filter_session_rows([("Tick", int(t)) for t in ts], sessions)
    assert ts[columnar.session_mask(ts, sessions)].tolist() == [row[1] for row in kept]


def _tick_rows(keys: list[tuple[int, int, int]]) -> list[tuple[Any, ...]]:
    return [("Tick", ts, ts, [], [], [], [], price, volume, i) for i, (ts, price, volume) in enumerate(keys)]


def _both_tick_rules(keys: list[tuple[int, int, int]]) -> tuple[Any, Any]:
    """Kept positions, statistics and the order of their counters: by the columnar mask, and by the row rule."""
    kept, stats = dedup.dedup_tick_rows(_tick_rows(keys))
    columns = [np.array(column, dtype=np.int64) for column in zip(*keys, strict=True)]
    mask, got = columnar.tick_keep_mask(*columns)
    by_mask = (np.flatnonzero(mask).tolist(), got, list(got.multiplicity_keys))
    return by_mask, ([row[9] for row in kept], stats, list(stats.multiplicity_keys))


@pytest.mark.parametrize("shuffled", [False, True])
@pytest.mark.parametrize("seed", range(4))
def test_tick_mask_equals_the_row_rule_in_any_order(seed: int, shuffled: bool) -> None:
    rng = random.Random(seed)
    keys: list[tuple[int, int, int]] = []
    ts = CONTEXT_START
    for i in range(1_500):
        ts += rng.choice([0, SECOND // 10, SECOND, 60 * SECOND])
        copies = [1, 2, 4, 11][i // 400] * rng.choice([1, 1, 1, 2])
        keys += [(ts, rng.randrange(3), rng.randrange(3))] * copies
    if shuffled:
        rng.shuffle(keys)
    by_mask, by_rows = _both_tick_rules(keys)
    assert by_mask == by_rows


def test_tick_mask_handles_a_run_longer_than_the_scanning_limit() -> None:
    long_run = [(CONTEXT_START, i % 40, i % 7) for i in range(columnar._MAX_SCANNED_RUN * 3)]
    by_mask, by_rows = _both_tick_rules(long_run + [(CONTEXT_START + SECOND, 1, 1)] * 3)
    assert by_mask == by_rows


def test_content_hash_covers_every_integer_width_and_sign() -> None:
    values = [0, 9, 10, 99, 100, 101, -1, -10, 2**63 - 1, -(2**63), 10**18, 10**18 - 1]
    rows = [("Tick", v, -v if v > -(2**63) else v, [v, *values], [], [v], [], v, v, 0) for v in values]
    rows.append(('od"d é', 1, 2, [], [], [], [], 3, 4, 5))
    columns = columnar.columns_from_rows(rows)
    assert columnar.columns_sha256(columns, np.arange(len(rows))) == rows_sha256(rows)


def test_columns_from_arrow_refuses_nulls() -> None:
    table = ArrowClient(_messy_rows(1, 50)).query_arrow("", {"start_ns": 0, "end_ns": 2**62})
    broken = table.set_column(1, "exch_ts", pa.array([None] * len(table), type=pa.int64()))
    with pytest.raises(ValueError, match="exch_ts holds nulls"):
        columnar.columns_from_arrow(broken)
