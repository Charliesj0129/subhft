"""``rows_sha256``: the content hash every governed window read carries (commit 7a07edcf5).

A run stamp that names a window but not the rows could not tell a rerun on unchanged data from a
rerun on a table that changed underneath it. These tests pin what the digest is a function of
(the rows, in order, value by value) and what it is not (the container type, the chunking, the
read's own counters), so ``evidence reproduce`` can compare two digests and mean something.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from decimal import Decimal
from typing import Any

import numpy as np
import pytest

from research.backtest.rolled_series import SessionCalendar, load_roll_protocol
from research.data_pipeline import dedup, reader
from research.data_pipeline.reader import GovernedReader, WindowRead, rows_sha256

_SCALE = reader.CK_PRICE_SCALE
_BID = 33_000 * _SCALE
_ASK = _BID + _SCALE
_T0 = 1_773_622_800_000_000_000  # 2026-03-16 09:00 Asia/Taipei, ns since epoch


def _bidask(i: int) -> tuple[Any, ...]:
    ts = _T0 + i * 1_000_000_000
    return ("BidAsk", ts, ts, [_BID + i * _SCALE], [_ASK + i * _SCALE], [3], [4], 0, 0, 0)


def _tick(i: int) -> tuple[Any, ...]:
    ts = _T0 + i * 1_000_000_000
    return ("Tick", ts, ts, [], [], [], [], _BID + i * _SCALE, i + 1, 1)


def _ten_rows() -> list[tuple[Any, ...]]:
    return [_bidask(i) if i % 2 == 0 else _tick(i) for i in range(10)]


def _window_read(rows: list[tuple[Any, ...]], **overrides: Any) -> WindowRead:
    fields: dict[str, Any] = {
        "symbol": "TMFC6",
        "start_ns": _T0,
        "end_ns": _T0 + 3_600_000_000_000,
        "rows": tuple(tuple(r) for r in rows),
        "rows_fetched": len(rows),
        "session_filtered": 0,
        "tick_dedup": dedup.DedupStats(rows_in=len(rows), rows_out=len(rows)),
        "bidask_removed": 0,
    }
    fields.update(overrides)
    return WindowRead(**fields)


# --- what the digest is a function of -----------------------------------------------------


def test_rows_sha256_is_equal_for_a_list_row_and_a_tuple_row_of_the_same_values() -> None:
    as_lists = [["BidAsk", 1, 2, [_BID], [_ASK], [3], [4], 0, 0, 0]]
    as_tuples = [("BidAsk", 1, 2, (_BID,), (_ASK,), (3,), (4,), 0, 0, 0)]
    assert rows_sha256(as_lists) == rows_sha256(as_tuples)


def test_rows_sha256_is_equal_for_a_list_and_a_tuple_of_rows() -> None:
    rows = _ten_rows()
    assert rows_sha256(rows) == rows_sha256(tuple(rows))


@pytest.mark.parametrize("chunk_rows", [1, 3, 4, 10, 11, 4096])
def test_rows_sha256_does_not_depend_on_the_chunk_size(monkeypatch: pytest.MonkeyPatch, chunk_rows: int) -> None:
    rows = _ten_rows()
    default = rows_sha256(rows)
    monkeypatch.setattr(reader, "_HASH_CHUNK_ROWS", chunk_rows)
    assert rows_sha256(rows) == default


def test_rows_sha256_is_the_sha256_of_comma_joined_compact_json_rows() -> None:
    # A sealed stamp keeps this digest for good, so the byte layout is a contract: a change would
    # make every earlier stamp compare as "data changed" against its own rerun.
    rows = [(1, 2), (3, 4)]
    assert rows_sha256(rows) == hashlib.sha256(b"[1,2],[3,4],").hexdigest()
    ten = _ten_rows()
    expected = b"".join(json.dumps(r, separators=(",", ":")).encode() + b"," for r in ten)
    assert rows_sha256(ten) == hashlib.sha256(expected).hexdigest()


def test_rows_sha256_gives_the_same_value_for_the_same_rows_every_time() -> None:
    assert rows_sha256(_ten_rows()) == rows_sha256(_ten_rows())
    assert len(rows_sha256(_ten_rows())) == 64


# --- what changes it ----------------------------------------------------------------------


def test_rows_sha256_changes_when_a_row_is_dropped() -> None:
    rows = _ten_rows()
    assert rows_sha256(rows[:-1]) != rows_sha256(rows)
    assert rows_sha256(rows[1:]) != rows_sha256(rows)


def test_rows_sha256_changes_when_a_row_is_duplicated() -> None:
    rows = _ten_rows()
    assert rows_sha256([*rows, rows[-1]]) != rows_sha256(rows)
    assert rows_sha256([rows[0], *rows]) != rows_sha256(rows)


def test_rows_sha256_changes_when_rows_are_reordered() -> None:
    rows = _ten_rows()
    swapped = [rows[1], rows[0], *rows[2:]]
    assert rows_sha256(swapped) != rows_sha256(rows)
    assert rows_sha256(list(reversed(rows))) != rows_sha256(rows)


def test_rows_sha256_changes_when_rows_are_reordered_across_a_chunk_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reader, "_HASH_CHUNK_ROWS", 3)
    rows = _ten_rows()
    swapped = [*rows[:2], rows[3], rows[2], *rows[4:]]  # rows 2 and 3 sit in different chunks
    assert rows_sha256(swapped) != rows_sha256(rows)


@pytest.mark.parametrize("position", [0, 4, 9])
def test_rows_sha256_changes_when_one_value_changes(position: int) -> None:
    rows = _ten_rows()
    edited = list(rows)
    row = list(edited[position])
    row[1] += 1  # one nanosecond of exch_ts
    edited[position] = tuple(row)
    assert rows_sha256(edited) != rows_sha256(rows)


def test_rows_sha256_changes_when_a_scaled_price_moves_by_one_tick_unit() -> None:
    before = [("Tick", 1, 1, [], [], [], [], _BID, 1, 1)]
    after = [("Tick", 1, 1, [], [], [], [], _BID + 1, 1, 1)]
    assert rows_sha256(before) != rows_sha256(after)


def test_rows_sha256_tells_a_missing_value_from_a_zero() -> None:
    assert rows_sha256([(1, None)]) != rows_sha256([(1, 0)])


def test_rows_sha256_tells_a_number_from_the_same_digits_as_text() -> None:
    assert rows_sha256([(1,)]) != rows_sha256([("1",)])


def test_rows_sha256_does_not_merge_rows_that_split_the_same_values_differently() -> None:
    assert rows_sha256([(1, 2), (3,)]) != rows_sha256([(1,), (2, 3)])


def test_rows_sha256_does_not_merge_nested_levels_into_the_row() -> None:
    assert rows_sha256([([1, 2], [3])]) != rows_sha256([([1], [2, 3])])


def test_rows_sha256_hashes_a_value_json_cannot_encode_by_its_text() -> None:
    day = dt.date(2026, 3, 16)
    first = rows_sha256([("Tick", day)])
    assert first == rows_sha256([("Tick", day)])
    assert first != rows_sha256([("Tick", day + dt.timedelta(days=1))])


def test_rows_sha256_hashes_a_numpy_scalar_as_its_python_value() -> None:
    plain = [("Tick", 1, 1, [], [], [], [], _BID, 5, 1)]
    numpy_row = [("Tick", np.int64(1), np.int64(1), [], [], [], [], np.int64(_BID), np.int64(5), np.int8(1))]
    assert rows_sha256(numpy_row) == rows_sha256(plain)


def test_rows_sha256_hashes_a_numpy_scalar_inside_a_price_list_as_its_python_value() -> None:
    plain = [("BidAsk", 1, 1, [_BID, _BID - _SCALE], [_ASK], [3, 2], [4], 0, 0, 0)]
    numpy_row = [
        (
            "BidAsk",
            1,
            1,
            [np.int64(_BID), np.int64(_BID - _SCALE)],
            np.array([_ASK], dtype=np.int64).tolist(),
            [np.int32(3), np.int32(2)],
            [np.uint16(4)],
            0,
            0,
            0,
        )
    ]
    assert rows_sha256(numpy_row) == rows_sha256(plain)


@pytest.mark.parametrize(
    ("numpy_value", "python_value"),
    [(np.float32(0.5), 0.5), (np.bool_(True), True), (np.uint64(7), 7), (np.str_("Tick"), "Tick")],
)
def test_rows_sha256_hashes_each_numpy_scalar_kind_as_its_python_value(numpy_value: Any, python_value: Any) -> None:
    assert rows_sha256([(numpy_value,)]) == rows_sha256([(python_value,)])


def test_rows_sha256_still_tells_two_numpy_values_apart() -> None:
    assert rows_sha256([(np.int64(5),)]) != rows_sha256([(np.int64(6),)])


def test_rows_sha256_changes_when_a_client_returns_another_type_for_a_column() -> None:
    # A value JSON cannot hold is hashed as its text, so a type change is not hidden behind equal digits.
    assert rows_sha256([(Decimal("5"),)]) != rows_sha256([(5,)])
    assert rows_sha256([(Decimal("5"),)]) == rows_sha256([(Decimal("5"),)])


# --- the empty read -----------------------------------------------------------------------


def test_rows_sha256_of_an_empty_read_is_stable_and_equal_for_every_empty_container() -> None:
    empty = rows_sha256(())
    assert empty == rows_sha256([])
    assert empty == hashlib.sha256(b"").hexdigest()


def test_rows_sha256_of_an_empty_read_is_not_the_value_of_any_row() -> None:
    assert rows_sha256([]) != rows_sha256([()])
    assert rows_sha256([]) != rows_sha256(_ten_rows())


def test_rows_sha256_of_an_empty_read_does_not_depend_on_the_chunk_size(monkeypatch: pytest.MonkeyPatch) -> None:
    default = rows_sha256([])
    monkeypatch.setattr(reader, "_HASH_CHUNK_ROWS", 1)
    assert rows_sha256([]) == default


# --- WindowRead.provenance ----------------------------------------------------------------


def test_provenance_carries_the_rows_sha256_of_the_rows_it_hands_on() -> None:
    read = _window_read(_ten_rows())
    prov = read.provenance()
    assert prov["rows_sha256"] == rows_sha256(read.rows)
    assert prov["rows_out"] == 10


def test_provenance_rows_sha256_of_an_empty_read_is_the_empty_digest() -> None:
    prov = _window_read([]).provenance()
    assert prov["rows_sha256"] == rows_sha256(())
    assert prov["rows_out"] == 0


def test_provenance_rows_sha256_follows_the_rows_not_the_counters() -> None:
    rows = _ten_rows()
    plain = _window_read(rows).provenance()["rows_sha256"]
    counted = _window_read(rows, rows_fetched=500, session_filtered=7, bidask_removed=3).provenance()["rows_sha256"]
    other = _window_read(rows[:-1]).provenance()["rows_sha256"]
    assert counted == plain
    assert other != plain


def test_provenance_is_json_serialisable_with_the_digest_in_it() -> None:
    decoded = json.loads(json.dumps(_window_read(_ten_rows()).provenance()))
    assert decoded["rows_sha256"] == rows_sha256(_ten_rows())


# --- through the reader: two reads of one table -------------------------------------------


class _Result:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.result_rows = rows


class _Table:
    """``hft.market_data`` for one symbol: answers the reader's window query, in exch_ts order."""

    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.rows = rows

    def query(self, sql: str, parameters: dict[str, Any] | None = None, settings: Any = None) -> _Result:
        params = dict(parameters or {})
        picked = [r for r in self.rows if params["start_ns"] <= r[1] < params["end_ns"]]
        return _Result(sorted(picked, key=lambda r: (r[1], r[2])))


@pytest.fixture(scope="module")
def calendar() -> SessionCalendar:
    return SessionCalendar("XTAI")


def _read_window(table: _Table, calendar: SessionCalendar) -> WindowRead:
    protocol = load_roll_protocol()
    return GovernedReader(table, calendar=calendar, protocol=protocol).read_window(
        "TMFC6", _T0, _T0 + 3_600_000_000_000
    )


def test_reader_gives_the_same_rows_sha256_for_two_reads_of_an_unchanged_table(calendar: SessionCalendar) -> None:
    table = _Table(_ten_rows())
    first = _read_window(table, calendar)
    second = _read_window(table, calendar)
    assert len(first.rows) == 10
    assert first.provenance()["rows_sha256"] == second.provenance()["rows_sha256"]
    assert first.provenance()["rows_sha256"] == rows_sha256(first.rows)


def test_reader_gives_another_rows_sha256_once_the_table_changed_underneath_it(calendar: SessionCalendar) -> None:
    table = _Table(_ten_rows())
    before = _read_window(table, calendar).provenance()
    table.rows.append(_bidask(20))
    after = _read_window(table, calendar).provenance()
    assert after["rows_out"] == before["rows_out"] + 1
    assert after["rows_sha256"] != before["rows_sha256"]


def test_reader_rows_sha256_sees_a_changed_value_that_leaves_every_count_alone(calendar: SessionCalendar) -> None:
    rows = _ten_rows()
    before = _read_window(_Table(rows), calendar).provenance()
    edited = list(rows)
    edited[3] = (*edited[3][:7], edited[3][7] + 1, *edited[3][8:])  # a Tick's price off by one unit
    after = _read_window(_Table(edited), calendar).provenance()
    assert (after["rows_fetched"], after["rows_out"]) == (before["rows_fetched"], before["rows_out"])
    assert after["rows_sha256"] != before["rows_sha256"]
