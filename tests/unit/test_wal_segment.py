"""The binary market data WAL must replay exactly what the JSON WAL replays."""

from __future__ import annotations

import hashlib
import importlib.util
import os
import random
import struct
import sys
from dataclasses import replace
from datetime import date
from types import SimpleNamespace

import numba
import numpy as np
import pytest
from clickhouse_connect.driver.ctypes import RespBuffCls
from clickhouse_connect.driver.query import QueryContext
from clickhouse_connect.driver.transform import NativeTransform

from hft_platform.recorder import wal, wal_segment
from hft_platform.recorder.loader import WALLoaderService
from hft_platform.recorder.wal_segment import (
    SegmentCorrupt,
    SegmentUnsupported,
    columns_from_rows,
    decode_segment,
    encode_segment,
    rows_from_columns,
)
from hft_platform.utils import jsonfast

NOW = 1_766_500_000_000_000_000
INT64 = (-(2**63), 2**63 - 1)


def _row(rng: random.Random, index: int) -> dict:
    tick = rng.random() < 0.3
    depth = [0] * 4 if tick else [rng.randrange(6) for _ in range(2) for _ in range(2)]
    exch_ts = NOW + index * 1_000_000 + rng.choice((0, 7))
    row = {
        "symbol": rng.choice(("2330", "TXFA6", "台積電")),
        "exchange": rng.choice(("TSE", "FUT")),
        "type": "Tick" if tick else rng.choice(("BidAsk", "Snapshot")),
        "exch_ts": exch_ts,
        "ingest_ts": exch_ts + rng.randrange(-5_000, 5_000_000),
        "price_scaled": rng.choice((0, 1_001_500_000, -3, *INT64)),
        "volume": rng.choice((0, 5, *INT64)),
        "bids_price": [rng.choice((1_001_000_000 - level * 500_000, *INT64)) for level in range(depth[0])],
        "bids_vol": [rng.randrange(1000) for _ in range(depth[1])],
        "asks_price": [1_002_000_000 + level * 500_000 for level in range(depth[2])],
        "asks_vol": [rng.randrange(1000) for _ in range(depth[3])],
        "seq_no": rng.randrange(2**63),
        "instrument_type": "option",
        "underlying": "TXF",
        "strike_scaled": rng.choice((0, 18_000_0000)),
        "option_right": rng.choice(("", "C", "P")),
        "expiry": rng.choice((date(1970, 1, 1), date(2026, 1, 21))),
    }
    if tick:
        row["trade_direction"] = rng.choice((-1, 0, 1))
    return row


def _rows(count: int, seed: int = 1) -> list[dict]:
    rng = random.Random(seed)
    return [_row(rng, index) for index in range(count)]


def _json_view(rows: list[dict]) -> list[dict]:
    return [{"trade_direction": 0, **jsonfast.loads(jsonfast.dumps(row))} for row in rows]


def _image(rows: list[dict], identity: str = "id") -> bytes:
    return b"".join(encode_segment(columns_from_rows(rows), identity))


def _reseal(body: bytes) -> bytes:
    return body + hashlib.sha256(body).digest()


class Client:
    """Keeps inserts in the shape ClickHouse would store them, one per token."""

    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.tokens: list[str] = []
        self.markers: set[str] = set()
        self.fail_marker = False

    def command(self, _query, parameters):
        return int(parameters["hash"] in self.markers)

    def _store(self, table, names, rows, settings):
        token = settings["insert_deduplication_token"]
        if token not in self.tokens:
            self.rows.extend({"table": table, **dict(zip(names, row, strict=True))} for row in rows)
        self.tokens.append(token)

    def insert(self, table, data, column_names, settings=None):
        if table == "hft._wal_dedup":
            if self.fail_marker:
                raise OSError("marker lost")
            self.markers.add(data[0][1])
            return
        self._store(table, column_names, data, settings)

    def raw_insert(self, table, column_names, insert_block, settings, fmt):
        assert fmt == "Native"
        source = SimpleNamespace(gen=iter([bytes(insert_block)]), close=lambda: None)
        result = NativeTransform().parse_response(RespBuffCls(source), QueryContext())
        assert list(result.column_names) == list(column_names)
        rows = [[list(v) if isinstance(v, (list, tuple)) else v for v in row] for row in result.result_rows]
        self._store(table, column_names, rows, settings)


@pytest.fixture
def make_writer(tmp_path, monkeypatch):
    writers = []

    def make(binary: bool, name: str = "wal"):
        monkeypatch.setenv("HFT_WAL_BINARY_MARKET_DATA", "1" if binary else "0")
        monkeypatch.setenv("HFT_WAL_BATCH_INTERVAL_MS", "3600000")
        monkeypatch.setattr(wal.WALBatchWriter, "_flush_timer_loop", lambda self: None)
        writer = wal.WALBatchWriter(str(tmp_path / name))
        writers.append(writer)
        return writer

    yield make
    for writer in writers:
        writer.stop()


def _loader(directory, client: Client) -> WALLoaderService:
    archive = directory / "archive"
    archive.mkdir(exist_ok=True)
    loader = WALLoaderService(str(directory), str(archive))
    loader.ch_client = client
    loader._insert_max_retries = 1
    loader._loader_concurrency = 1
    return loader


def _names(directory, pattern: str) -> list[str]:
    return sorted(path.name for path in directory.glob(pattern))


@pytest.mark.parametrize("seed", range(20))
def test_rows_survive_encoding_unchanged(seed):
    rows = _rows(200, seed)
    assert rows_from_columns(decode_segment(_image(rows))) == _json_view(rows)


@pytest.mark.parametrize("columnar", [False, True])
@pytest.mark.asyncio
async def test_binary_replay_inserts_the_rows_the_json_path_inserts(tmp_path, make_writer, columnar):
    rows = _rows(300)
    stored = {}
    for binary in (False, True):
        writer = make_writer(binary, f"wal{binary}")
        if columnar:
            names = [*rows[0], "trade_direction"] if "trade_direction" not in rows[0] else list(rows[0])
            values = [[row.get(name, 0) for row in rows] for name in names]
            assert await writer.add_columnar("hft.market_data", names, values, len(rows)) is True
        else:
            await writer.add("market_data", [dict(row) for row in rows])
        assert await writer.flush() is True
        directory = tmp_path / f"wal{binary}"
        assert len(_names(directory, "*.walb")) == int(binary)
        assert len(_names(directory, "*.jsonl")) == int(not binary)
        client = Client()
        _loader(directory, client).process_files(force=True)
        assert not _names(directory, "batch_*")
        stored[binary] = client.rows
    assert len(stored[True]) == len(rows)
    assert stored[True] == stored[False]


@pytest.mark.asyncio
async def test_switch_is_off_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("HFT_WAL_BINARY_MARKET_DATA", raising=False)
    writer = wal.WALBatchWriter(str(tmp_path))
    await writer.add("market_data", _rows(3))
    await writer.flush()
    writer.stop()
    assert not _names(tmp_path, "*.walb")
    assert len(_names(tmp_path, "*.jsonl")) == 1


@pytest.mark.asyncio
async def test_money_tables_stay_json(tmp_path, make_writer):
    writer = make_writer(True)
    await writer.add("fills", [{"fill_id": "f1", "price_scaled": 1}])
    await writer.add("orders", [{"order_id": "o1", "price_scaled": 1}])
    await writer.add("market_data", _rows(3))
    await writer.flush()
    directory = tmp_path / "wal"
    (json_name,) = _names(directory, "*.jsonl")
    text = (directory / json_name).read_text()
    assert '"f1"' in text and '"o1"' in text and "market_data" not in text
    assert len(_names(directory, "*.walb")) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"extra": 1},
        {"price_scaled": 100.5},
        {"price_scaled": None},
        {"volume": 2**63},
        {"ingest_ts": 0},
        {"seq_no": -1},
        {"trade_direction": 200},
        {"bids_price": [1] * 6},
        {"bids_price": None},
        {"bids_vol": [1.5]},
        {"symbol": None},
        {"symbol": ["2330"]},
        {"strike_scaled": 1.5},
        {"expiry": "9999-01-01"},
    ],
)
@pytest.mark.asyncio
async def test_rows_the_format_cannot_hold_stay_json(tmp_path, make_writer, change):
    rows = _rows(4)
    rows[2] = {**rows[2], **change}
    with pytest.raises(SegmentUnsupported):
        columns_from_rows(rows)
    if change.get("volume") == 2**63:
        return
    writer = make_writer(True)
    await writer.add("market_data", rows)
    assert await writer.flush() is True
    assert not _names(tmp_path / "wal", "*.walb")
    assert len(_names(tmp_path / "wal", "*.jsonl")) == 1


def test_missing_field_is_refused():
    rows = _rows(2)
    del rows[1]["seq_no"]
    with pytest.raises(SegmentUnsupported):
        columns_from_rows(rows)


def test_writer_keeps_json_when_the_format_is_unavailable(tmp_path, monkeypatch):
    def broken():
        raise RuntimeError("no compiler cache")

    monkeypatch.setattr(wal_segment, "warm_up", broken)
    monkeypatch.setenv("HFT_WAL_BINARY_MARKET_DATA", "1")
    writer = wal.WALBatchWriter(str(tmp_path))
    writer.stop()
    assert writer._segment_enabled is False


def test_every_truncation_and_every_changed_byte_is_refused():
    image = _image(_rows(8))
    for size in range(len(image)):
        with pytest.raises(SegmentCorrupt):
            decode_segment(image[:size])
        changed = bytearray(image)
        changed[size] ^= 0x10
        with pytest.raises(SegmentCorrupt):
            decode_segment(bytes(changed))


def test_resealed_payload_that_disagrees_with_its_header_is_refused():
    rows = _rows(8)
    image = _image(rows)
    body = 12 + struct.unpack_from("<I", image, 8)[0]
    header = jsonfast.loads(image[12:body])
    payload = image[body:-32]

    def sealed(changes, data=payload):
        text = jsonfast.dumps({**header, "payload": len(data), **changes})
        return _reseal(image[:8] + struct.pack("<I", len(text)) + text + data)

    assert rows_from_columns(decode_segment(sealed({}))) == _json_view(rows)
    changes = (
        {"rows": 7},
        {"rows": 9},
        {"rows": 0},
        {"levels": [0, 0, 0, 0]},
        {"levels": [1]},
        {"levels": [10**12] * 4},
        {"idents": header["idents"][:1]},
        {"idents": [["2330"]]},
        {"table": "orders"},
        {"payload": len(payload) - 1},
    )
    for change in changes:
        with pytest.raises(SegmentCorrupt):
            decode_segment(sealed(change))
    for data in (payload[:-1], payload + b"\0", b"\xff" * len(payload)):
        with pytest.raises(SegmentCorrupt):
            decode_segment(sealed({}, data))


def test_damaged_segment_is_quarantined_with_its_bytes(tmp_path):
    damaged = _image(_rows(20))[:-40]
    (tmp_path / "batch_1766500000000000000_1.walb").write_bytes(damaged)
    client = Client()
    _loader(tmp_path, client).process_files(force=True)
    assert client.tokens == []
    (kept,) = [path for path in (tmp_path / "corrupt").iterdir() if path.suffix != ".meta"]
    assert kept.read_bytes() == damaged


def test_lost_marker_keeps_the_file_and_repeats_the_same_token(tmp_path):
    rows = _rows(20)
    (tmp_path / "batch_1766500000000000000_1.walb").write_bytes(_image(rows))
    client = Client()
    client.fail_marker = True
    _loader(tmp_path, client).process_files(force=True)
    assert len(_names(tmp_path, "*.walb")) == 1
    client.fail_marker = False
    _loader(tmp_path, client).process_files(force=True)
    assert len(client.tokens) == 2 and len(set(client.tokens)) == 1
    assert len(client.rows) == len(rows)
    assert len(_names(tmp_path / "archive", "*.walb")) == 1


def test_copied_file_is_a_duplicate_but_an_equal_batch_is_not(tmp_path):
    rows = _rows(5)
    first, second = _image(rows, "first"), _image(rows, "second")
    for index, image in enumerate((first, first, second)):
        (tmp_path / f"batch_{NOW + index}_1.walb").write_bytes(image)
    client = Client()
    _loader(tmp_path, client).process_files(force=True)
    assert len(client.tokens) == 2
    assert len(client.rows) == 2 * len(rows)


def test_failed_publication_retries_only_unpublished_rows(tmp_path, make_writer, monkeypatch):
    monkeypatch.setattr(wal_segment, "MAX_SEGMENT_ROWS", 10)
    writer = make_writer(True)
    rows = _rows(25)
    data = {"market_data": list(rows)}
    link, calls = os.link, []

    def fail_second(source, target):
        calls.append(target)
        if len(calls) == 2:
            raise OSError("disk error")
        link(source, target)

    monkeypatch.setattr(wal.os, "link", fail_second)
    with pytest.raises(OSError, match="disk error"):
        writer._write_batch_sync(data, 0)
    assert data["market_data"] == rows[10:]
    writer._write_batch_sync(data, 0)
    client = Client()
    _loader(tmp_path / "wal", client).process_files(force=True)
    assert [row["seq_no"] for row in client.rows] == [row["seq_no"] for row in rows]
    assert not _names(tmp_path / "wal", "*.tmp")


def test_consecutive_blocks_on_one_thread_carry_their_own_rows(tmp_path):
    sizes = (40, 3, 90)
    parts = [_rows(size, seed) for seed, size in enumerate(sizes)]
    for index, part in enumerate(parts):
        (tmp_path / f"batch_{NOW + index}_1.walb").write_bytes(_image(part, str(index)))
    client = Client()
    _loader(tmp_path, client).process_files(force=True)
    assert [row["seq_no"] for row in client.rows] == [row["seq_no"] for part in parts for row in part]


def test_strict_order_and_claims_apply_to_segments(tmp_path):
    client = Client()
    loader = _loader(tmp_path, client)
    path = tmp_path / f"batch_{NOW}_1.walb"
    path.write_bytes(_image(_rows(5)))
    other = _loader(tmp_path, client)
    assert other._claim_registry.try_claim(path.name)
    assert loader._process_single_file(str(path), force=True) is False
    assert path.exists() and not client.tokens
    other._claim_registry.release_claim(path.name)
    loader._last_processed_ts = NOW + 1
    assert loader._process_single_file(str(path), force=True) is False
    assert (tmp_path / "corrupt" / path.name).exists() and not client.tokens


@pytest.mark.parametrize("manifest", [False, True])
def test_mixed_backlog_replays_in_file_order(tmp_path, manifest):
    rows = _rows(9)
    for index in range(3):
        part = rows[index * 3 : index * 3 + 3]
        if index == 1:
            text = b"".join(jsonfast.dumps(row) + b"\n" for row in part)
            (tmp_path / f"market_data_{NOW + index}_1.jsonl").write_bytes(text)
        else:
            (tmp_path / f"batch_{NOW + index}_1.walb").write_bytes(_image(part, str(index)))
    client = Client()
    loader = _loader(tmp_path, client)
    loader._manifest_enabled = manifest
    loader.process_files(force=True)
    assert [row["seq_no"] for row in client.rows] == [row["seq_no"] for row in rows]
    assert loader._processed_files_total == 3
    if manifest:
        assert {name for name in loader._manifest if name.endswith(".walb")} == set(
            _names(tmp_path / "archive", "*.walb")
        )


@pytest.fixture(scope="module")
def interpreted():
    """wal_segment loaded again with the JIT disabled, so the varint kernels run as Python."""
    name = "hft_platform.recorder._wal_segment_interpreted"
    spec = importlib.util.spec_from_file_location(name, wal_segment.__file__)
    module = importlib.util.module_from_spec(spec)
    previous = numba.config.DISABLE_JIT
    numba.config.DISABLE_JIT = 1
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        numba.config.DISABLE_JIT = previous
        del sys.modules[name]
    return module


def _whole_unit_rows(count: int) -> list[dict]:
    rows = _rows(count, seed=5)
    for row in rows:
        row["exch_ts"] -= row["exch_ts"] % 1_000
        row["price_scaled"] = row["price_scaled"] // 10_000 * 10_000 if abs(row["price_scaled"]) < 2**60 else 0
        for name in ("bids_price", "asks_price"):
            row[name] = [value // 10_000 * 10_000 if abs(value) < 2**60 else 10_000 for value in row[name]]
    return rows


@pytest.mark.parametrize("rows", [_rows(64, seed=2), _rows(64, seed=3), _whole_unit_rows(64)], ids=["a", "b", "units"])
def test_interpreted_kernels_write_and_read_the_same_bytes_as_compiled(interpreted, rows):
    image = _image(rows)
    mirrored = b"".join(interpreted.encode_segment(interpreted.columns_from_rows(rows), "id"))

    assert mirrored == image
    assert interpreted.rows_from_columns(interpreted.decode_segment(image)) == _json_view(rows)


def test_interpreted_decoder_refuses_the_streams_the_compiled_decoder_refuses(interpreted):
    rows = _rows(8)
    image = _image(rows)
    body = 12 + struct.unpack_from("<I", image, 8)[0]
    header = jsonfast.loads(image[12:body])
    payload = image[body:-32]

    def sealed(changes, data=payload):
        text = jsonfast.dumps({**header, "payload": len(data), **changes})
        return _reseal(image[:8] + struct.pack("<I", len(text)) + text + data)

    damaged = [
        sealed({"rows": 7}),
        sealed({"rows": 9}),
        sealed({"levels": [0, 0, 0, 0]}),
        sealed({"idents": header["idents"][:1]}),
        sealed({}, payload[:-1]),
        sealed({}, payload + b"\0"),
        sealed({}, b"\xff" * len(payload)),
        sealed({"rows": 1}, b"\0\0\0\0"),
    ]
    for blob in damaged:
        with pytest.raises(SegmentCorrupt) as compiled:
            decode_segment(blob)
        with pytest.raises(interpreted.SegmentCorrupt) as mirrored:
            interpreted.decode_segment(blob)
        assert str(mirrored.value) == str(compiled.value)


@pytest.mark.parametrize(
    "names, rows_given, message",
    [
        (("symbol", "surprise"), 1, "unexpected market data columns"),
        (("symbol", "symbol"), 1, "unexpected market data columns"),
        (("symbol", "exchange"), 1, "incomplete market data columns"),
    ],
)
def test_columns_that_are_not_the_market_data_columns_are_refused(names, rows_given, message):
    with pytest.raises(SegmentUnsupported, match=message):
        wal_segment.columns_from_lists(names, [["x"]] * len(names), rows_given)


@pytest.mark.parametrize(
    "damage, message",
    [
        (lambda c: c.slice(0, 0), "a segment holds"),
        (lambda c: replace(c, code=np.full_like(c.code, len(c.idents))), "instrument codes"),
        (lambda c: replace(c, counts=np.full_like(c.counts, 6)), "book depth"),
        (lambda c: replace(c, counts=np.zeros_like(c.counts)), "do not match the level counts"),
    ],
    ids=["empty", "code", "depth", "levels"],
)
def test_encoder_refuses_columns_that_contradict_themselves(damage, message):
    columns = columns_from_rows(_rows(16))

    with pytest.raises(SegmentUnsupported, match=message):
        encode_segment(damage(columns), "id")
