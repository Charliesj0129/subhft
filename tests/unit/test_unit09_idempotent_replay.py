"""Crash injection at every boundary of WAL and DLQ replay against a durable fake ClickHouse.

The fake sink mirrors what scripts/roadmap/unit09_dedup_token_probe.py measured on
ClickHouse 25.12: a table with a non-zero non_replicated_deduplication_window drops
a block whose insert_deduplication_token it already remembers, block by block, and
a table without the window ignores the token. No broker or network is used.
"""

from __future__ import annotations

import json
import multiprocessing
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hft_platform.recorder import _loader_batch, _loader_ch, _loader_wal
from hft_platform.recorder._loader_batch import _TABLE_FORMATTERS
from hft_platform.recorder._loader_replay import replay_content_hash
from hft_platform.recorder.loader import WALLoaderService
from hft_platform.recorder.schema import MIGRATIONS_DIR, _extract_up_statements

KINDS = ["wal", "batch", "dlq"]
EXPECTED_IDS = ["one", "two"]
VIEW_TARGETS = {"hft.ohlcv_1m_state", "hft.latency_stats_1m"}
TABLES_WITHOUT_DDL = {"hft.risk_log"}


class ProcessCrash(BaseException):
    """Bypass operational exception handlers like an abrupt process exit."""


class DurableClickHouse:
    """Keep accepted rows, markers, and block ids across loader restarts."""

    def __init__(self, window=10000, block_rows=1_000_000):
        self.window = window
        self.block_rows = block_rows
        self.tables = {}
        self.markers = set()
        self.block_ids = {}
        self.settings_log = []
        self.insert_calls = 0
        self.failures = {}
        self.fail_marker = False
        self.lookup_failure = False

    def command(self, statement, parameters=None):
        assert statement.startswith("SELECT count() FROM hft._wal_dedup")
        if self.lookup_failure:
            raise ConnectionError("marker lookup unavailable")
        return int((parameters["table_name"], parameters["hash"]) in self.markers)

    def insert(self, table, data, column_names, settings=None):
        if table == "hft._wal_dedup":
            if self.fail_marker:
                raise ConnectionError("marker write unavailable")
            self.markers.add(tuple(data[0][:2]))
            return
        self.insert_calls += 1
        self.settings_log.append(dict(settings or {}))
        mode = self.failures.get(self.insert_calls)
        if mode == "crash_before_commit":
            raise ProcessCrash()
        if mode == "reject":
            raise ConnectionError("insert outcome unknown")
        rows = [dict(zip(column_names, row, strict=True)) for row in data]
        token = (settings or {}).get("insert_deduplication_token")
        for index in range(0, len(rows), self.block_rows):
            block = rows[index : index + self.block_rows]
            if token is not None and self.window > 0:
                block_id = f"{token}_{index // self.block_rows}"
                remembered = self.block_ids.setdefault(table, [])
                if block_id in remembered:
                    continue
                remembered.append(block_id)
                del remembered[: -self.window]
            self.tables.setdefault(table, []).extend(block)
            if mode == "crash_after_first_block" and index == 0:
                raise ProcessCrash()
        if mode == "crash_after_commit":
            raise ProcessCrash()
        if mode == "lose_response":
            raise ConnectionError("insert committed but response lost")


def make_loader(directory, sink, dedup=True, retries=1):
    wal = directory / "wal"
    archive = directory / "archive"
    wal.mkdir(parents=True, exist_ok=True)
    archive.mkdir(exist_ok=True)
    loader = WALLoaderService(wal_dir=str(wal), archive_dir=str(archive))
    loader.ch_client = sink
    loader.metrics = None
    loader._dedup_enabled = dedup
    loader._strict_order = False
    loader._insert_max_retries = retries
    return loader


def make_rows():
    return [
        {"order_id": "one", "price_scaled": 1_001_500, "qty": 1, "ingest_ts": 17},
        {"order_id": "two", "price_scaled": 1_001_600, "qty": 2, "ingest_ts": 18},
    ]


def write_source(loader, kind, rows=None, stamp=0):
    rows = make_rows() if rows is None else rows
    if kind == "dlq":
        loader._write_to_dlq("orders", rows, "synthetic")
        return sorted(Path(loader.dlq_dir).glob("*.jsonl"))[-1]
    path = Path(loader.wal_dir) / f"orders_{1700000000000000000 + stamp}.jsonl"
    if kind == "batch":
        path = path.with_name(f"batch_{1700000000000000000 + stamp}_0.jsonl")
        rows = [{"__wal_table__": "hft.orders"}, *rows]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return path


def replay(loader, kind, path):
    if kind == "dlq":
        return loader.replay_dlq()["replayed"] == 1
    return loader._process_single_file(str(path), force=True)


def stored_ids(sink):
    return [row["order_id"] for row in sink.tables.get("hft.orders", [])]


def assert_archived(loader, path):
    assert not path.exists()
    assert (Path(loader.archive_dir) / path.name).exists()


@pytest.fixture(autouse=True)
def instant_backoff(monkeypatch):
    monkeypatch.setattr(_loader_ch, "compute_insert_backoff", lambda svc, attempt: 0.0)


@pytest.mark.parametrize("kind", KINDS)
def test_replay_after_crash_before_insert_stores_rows_once(tmp_path, kind):
    sink = DurableClickHouse()
    loader = make_loader(tmp_path, sink)
    path = write_source(loader, kind)
    sink.failures = {1: "crash_before_commit"}
    with pytest.raises(ProcessCrash):
        replay(loader, kind, path)
    assert path.exists()
    assert not sink.tables
    restarted = make_loader(tmp_path, sink)
    assert replay(restarted, kind, path)
    assert stored_ids(sink) == EXPECTED_IDS
    assert_archived(restarted, path)


@pytest.mark.parametrize("kind", KINDS)
def test_replay_after_crash_between_insert_and_marker_stores_rows_once(tmp_path, kind):
    sink = DurableClickHouse()
    loader = make_loader(tmp_path, sink)
    path = write_source(loader, kind)
    sink.failures = {1: "crash_after_commit"}
    with pytest.raises(ProcessCrash):
        replay(loader, kind, path)
    assert path.exists()
    assert not sink.markers
    assert stored_ids(sink) == EXPECTED_IDS
    restarted = make_loader(tmp_path, sink)
    assert replay(restarted, kind, path)
    assert stored_ids(sink) == EXPECTED_IDS
    assert [row["price_scaled"] for row in sink.tables["hft.orders"]] == [1_001_500, 1_001_600]
    assert_archived(restarted, path)


@pytest.mark.parametrize("kind", KINDS)
def test_replay_after_crash_before_marker_write_stores_rows_once(tmp_path, monkeypatch, kind):
    sink = DurableClickHouse()
    loader = make_loader(tmp_path, sink)
    path = write_source(loader, kind)

    def crash_before_marker(*args):
        raise ProcessCrash()

    monkeypatch.setattr(loader, "_record_dedup", crash_before_marker)
    with pytest.raises(ProcessCrash):
        replay(loader, kind, path)
    assert path.exists()
    assert not sink.markers
    restarted = make_loader(tmp_path, sink)
    assert replay(restarted, kind, path)
    assert stored_ids(sink) == EXPECTED_IDS
    assert sink.markers == {("orders", next(iter(sink.markers))[1])}
    assert_archived(restarted, path)


@pytest.mark.parametrize("kind", KINDS)
def test_replay_after_crash_after_marker_write_skips_insert(tmp_path, monkeypatch, kind):
    sink = DurableClickHouse()
    loader = make_loader(tmp_path, sink)
    path = write_source(loader, kind)
    record = loader._record_dedup

    def crash_after_marker(*args):
        record(*args)
        raise ProcessCrash()

    monkeypatch.setattr(loader, "_record_dedup", crash_after_marker)
    with pytest.raises(ProcessCrash):
        replay(loader, kind, path)
    assert path.exists()
    assert len(sink.markers) == 1
    restarted = make_loader(tmp_path, sink)
    assert replay(restarted, kind, path)
    assert sink.insert_calls == 1
    assert stored_ids(sink) == EXPECTED_IDS
    assert_archived(restarted, path)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("boundary", ["link", "fsync", "unlink"])
@pytest.mark.parametrize("side", ["before", "after"])
def test_replay_after_crash_at_archive_boundary_stores_rows_once(tmp_path, monkeypatch, kind, boundary, side):
    sink = DurableClickHouse()
    loader = make_loader(tmp_path, sink)
    path = write_source(loader, kind)
    archive = _loader_wal._archive_without_overwrite
    primitive = getattr(_loader_wal.os, boundary)

    def archive_with_crash(source, destination):
        def interrupt(*args):
            if side == "before":
                raise ProcessCrash()
            primitive(*args)
            raise ProcessCrash()

        with monkeypatch.context() as patch:
            patch.setattr(_loader_wal.os, boundary, interrupt)
            archive(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(_loader_wal, "_archive_without_overwrite", archive_with_crash)
        with pytest.raises(ProcessCrash):
            replay(loader, kind, path)
    assert stored_ids(sink) == EXPECTED_IDS
    archive_path = Path(loader.archive_dir) / path.name
    assert path.exists() or archive_path.exists()
    restarted = make_loader(tmp_path, sink)
    if path.exists():
        assert replay(restarted, kind, path)
    assert_archived(restarted, path)
    assert stored_ids(sink) == EXPECTED_IDS
    assert sink.insert_calls == 1


@pytest.mark.parametrize("kind", KINDS)
def test_insert_retry_after_lost_response_stores_rows_once(tmp_path, kind):
    sink = DurableClickHouse()
    loader = make_loader(tmp_path, sink, retries=3)
    path = write_source(loader, kind)
    sink.failures = {1: "lose_response"}
    assert replay(loader, kind, path)
    assert sink.insert_calls == 2
    assert stored_ids(sink) == EXPECTED_IDS
    assert_archived(loader, path)


@pytest.mark.parametrize("kind", KINDS)
def test_replay_after_crash_between_insert_blocks_stores_each_row_once(tmp_path, kind):
    sink = DurableClickHouse(block_rows=1)
    loader = make_loader(tmp_path, sink)
    path = write_source(loader, kind)
    sink.failures = {1: "crash_after_first_block"}
    with pytest.raises(ProcessCrash):
        replay(loader, kind, path)
    assert path.exists()
    assert stored_ids(sink) == ["one"]
    restarted = make_loader(tmp_path, sink)
    assert replay(restarted, kind, path)
    assert stored_ids(sink) == EXPECTED_IDS
    assert_archived(restarted, path)


def test_replay_after_crash_between_batch_sections_stores_each_section_once(tmp_path, monkeypatch):
    sink = DurableClickHouse()
    loader = make_loader(tmp_path, sink)
    first, second = make_rows()
    path = Path(loader.wal_dir) / "batch_1700000000000000000_0.jsonl"
    lines = [{"__wal_table__": "hft.orders"}, first, {"__wal_table__": "hft.orders"}, second]
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))

    def crash_before_marker(*args):
        raise ProcessCrash()

    monkeypatch.setattr(loader, "_record_dedup", crash_before_marker)
    with pytest.raises(ProcessCrash):
        replay(loader, "batch", path)
    assert stored_ids(sink) == ["one"]
    restarted = make_loader(tmp_path, sink)
    assert replay(restarted, "batch", path)
    assert stored_ids(sink) == EXPECTED_IDS
    assert_archived(restarted, path)


@pytest.mark.parametrize(("first", "second"), [("wal", "dlq"), ("dlq", "wal"), ("batch", "dlq"), ("dlq", "batch")])
def test_replay_of_same_rows_from_wal_and_dlq_stores_rows_once(tmp_path, first, second):
    sink = DurableClickHouse()
    loader = make_loader(tmp_path, sink)
    paths = {kind: write_source(loader, kind) for kind in {first, second}}
    assert replay(loader, first, paths[first])
    assert replay(loader, second, paths[second])
    assert sink.insert_calls == 1
    assert stored_ids(sink) == EXPECTED_IDS
    assert_archived(loader, paths[first])
    assert_archived(loader, paths[second])


@pytest.mark.parametrize("kind", KINDS)
def test_replay_defers_when_marker_lookup_fails(tmp_path, kind):
    sink = DurableClickHouse()
    loader = make_loader(tmp_path, sink)
    path = write_source(loader, kind)
    sink.lookup_failure = True
    assert not replay(loader, kind, path)
    assert path.exists()
    assert sink.insert_calls == 0
    sink.lookup_failure = False
    restarted = make_loader(tmp_path, sink)
    assert replay(restarted, kind, path)
    assert sink.insert_calls == 1
    assert stored_ids(sink) == EXPECTED_IDS


@pytest.mark.parametrize("kind", KINDS)
def test_replay_of_copy_after_marker_write_failure_stores_rows_once(tmp_path, kind):
    sink = DurableClickHouse()
    loader = make_loader(tmp_path, sink)
    path = write_source(loader, kind)
    sink.fail_marker = True
    assert not replay(loader, kind, path)
    assert not sink.markers
    assert path.exists()
    assert not (Path(loader.archive_dir) / path.name).exists()
    sink.fail_marker = False
    assert replay(make_loader(tmp_path, sink), kind, path)
    assert_archived(loader, path)
    copy = write_source(loader, kind, stamp=1)
    assert replay(make_loader(tmp_path, sink), kind, copy)
    assert sink.insert_calls == 2
    assert stored_ids(sink) == EXPECTED_IDS


def test_replay_token_names_destination_and_content_not_file(tmp_path):
    tokens = []
    for index, kind in enumerate(["wal", "dlq"]):
        sink = DurableClickHouse()
        loader = make_loader(tmp_path / str(index), sink)
        assert replay(loader, kind, write_source(loader, kind))
        tokens.append(sink.settings_log[0]["insert_deduplication_token"])
    other_sink = DurableClickHouse()
    other = make_loader(tmp_path / "other", other_sink)
    changed = make_rows()
    changed[1]["qty"] = 3
    assert replay(other, "wal", write_source(other, "wal", changed))
    other_token = other_sink.settings_log[0]["insert_deduplication_token"]
    assert tokens[0] == tokens[1]
    assert tokens[0].startswith("hft.orders:")
    assert other_token != tokens[0]


def test_replay_insert_requests_synchronous_view_deduplicated_insert(tmp_path):
    sink = DurableClickHouse()
    loader = make_loader(tmp_path, sink)
    assert replay(loader, "wal", write_source(loader, "wal"))
    settings = sink.settings_log[0]
    assert settings["async_insert"] == 0
    assert settings["insert_deduplicate"] == 1
    assert settings["deduplicate_blocks_in_dependent_materialized_views"] == 1


def test_replay_with_dedup_disabled_sends_no_token_and_no_marker(tmp_path):
    sink = DurableClickHouse()
    loader = make_loader(tmp_path, sink, dedup=False)
    path = write_source(loader, "wal")
    assert replay(loader, "wal", path)
    assert sink.settings_log == [{}]
    assert not sink.markers
    assert stored_ids(sink) == EXPECTED_IDS


def test_dedup_context_is_cleared_after_a_crashing_insert(tmp_path):
    sink = DurableClickHouse()
    loader = make_loader(tmp_path, sink)
    path = write_source(loader, "wal")
    sink.failures = {1: "crash_after_commit"}
    with pytest.raises(ProcessCrash):
        replay(loader, "wal", path)
    assert replay_content_hash.get() is None
    assert loader.insert_batch("orders", [{"order_id": "three", "price_scaled": 1, "qty": 1, "ingest_ts": 19}])
    assert sink.settings_log[-1] == {}


def test_insert_without_token_leaves_client_call_unchanged():
    svc = SimpleNamespace(ch_client=MagicMock(), metrics=None, _insert_max_retries=1, _ch_lock=MagicMock())
    assert _loader_ch.insert_with_retry(svc, "hft.orders", ["order_id"], [[1]], "orders", 1)
    svc.ch_client.insert.assert_called_once_with("hft.orders", [[1]], column_names=["order_id"])


def test_insert_with_token_sends_the_same_token_on_every_attempt():
    client = MagicMock()
    client.insert.side_effect = [ConnectionError("lost"), None]
    svc = SimpleNamespace(
        ch_client=client,
        metrics=None,
        _insert_max_retries=2,
        _ch_lock=MagicMock(),
    )
    assert _loader_ch.insert_with_retry(
        svc, "hft.orders", ["order_id"], [[1]], "orders", 1, dedup_token="hft.orders:abc"
    )
    tokens = [call.kwargs["settings"]["insert_deduplication_token"] for call in client.insert.call_args_list]
    assert tokens == ["hft.orders:abc", "hft.orders:abc"]


def test_migration_sets_dedup_window_on_every_table_the_loader_inserts_into():
    path = Path(MIGRATIONS_DIR) / "20261204_001_enable_insert_dedup_window.sql"
    statements = _extract_up_statements(path.read_text())
    altered = {}
    for statement in statements:
        words = " ".join(line for line in statement.splitlines() if not line.lstrip().startswith("--")).split()
        assert words[:2] == ["ALTER", "TABLE"]
        assert words[3:7] == ["MODIFY", "SETTING", "non_replicated_deduplication_window", "="]
        assert int(words[7]) > 0
        altered[words[2]] = int(words[7])
    loader_tables = {entry[0] for entry in _TABLE_FORMATTERS.values()}
    assert set(altered) == (loader_tables - TABLES_WITHOUT_DDL) | VIEW_TARGETS
    assert len(statements) == len(altered)


def test_migration_view_targets_are_real_materialized_view_targets():
    texts = [path.read_text() for path in sorted(Path(MIGRATIONS_DIR).glob("*.sql"))]
    for target in VIEW_TARGETS:
        assert any(f"TO {target} AS" in text for text in texts)


@pytest.mark.parametrize("kind", KINDS)
def test_replay_defers_when_schema_initialization_fails(tmp_path, monkeypatch, kind):
    sink = DurableClickHouse(window=0)
    loader = make_loader(tmp_path, sink)
    path = write_source(loader, kind)
    monkeypatch.setattr(_loader_ch, "get_ch_client", lambda **kwargs: sink)

    def migration_failure(client):
        raise RuntimeError("dedup window migration failed")

    monkeypatch.setattr(_loader_ch, "apply_schema", migration_failure)
    loader.connect()
    assert loader.ch_client is None
    assert not replay(loader, kind, path)
    assert path.exists()
    assert sink.insert_calls == 0
    assert not sink.markers


@pytest.mark.parametrize("table", list(_TABLE_FORMATTERS))
@pytest.mark.parametrize(
    "row",
    [
        {"timestamp": 17, "ingest_ts": 18, "ts": 17},
        {"timestamp": 17, "ingest_ts": 18, "ts": 17, "exch_ts": 4_102_444_800_000_000_000, "price_scaled": 1_001_500},
    ],
)
def test_replay_formatter_is_stable_across_restart_and_partition_change(monkeypatch, table, row):
    formatter = _TABLE_FORMATTERS[table][1]
    monkeypatch.setattr(_loader_batch, "_TS_MAX_FUTURE_NS", 1)
    context = replay_content_hash.set("same-content")
    try:
        monkeypatch.setattr(_loader_batch.timebase, "now_ns", lambda: 1_700_000_000_000_000_000)
        first = formatter([row])
        monkeypatch.setattr(_loader_batch.timebase, "now_ns", lambda: 1_800_000_000_000_000_000)
        second = formatter([row])
    finally:
        replay_content_hash.reset(context)
    assert first == second
    if "price_scaled" in first[0]:
        price = first[1][0][first[0].index("price_scaled")]
        assert isinstance(price, int)
        assert price == row.get("price_scaled", 0)


@pytest.mark.parametrize("kind", KINDS)
def test_replay_after_marker_response_loss_keeps_source_until_confirmed(tmp_path, monkeypatch, kind):
    sink = DurableClickHouse()
    loader = make_loader(tmp_path, sink)
    path = write_source(loader, kind)
    insert = sink.insert

    def lose_marker_response(table, data, **kwargs):
        insert(table, data, **kwargs)
        if table == "hft._wal_dedup":
            raise ConnectionError("marker committed but response lost")

    monkeypatch.setattr(sink, "insert", lose_marker_response)
    assert not replay(loader, kind, path)
    assert path.exists()
    assert len(sink.markers) == 1
    restarted = make_loader(tmp_path, sink)
    assert replay(restarted, kind, path)
    assert stored_ids(sink) == EXPECTED_IDS
    assert sink.insert_calls == 1
    assert_archived(restarted, path)


@pytest.mark.parametrize("kind", KINDS)
def test_replay_without_persisted_timestamp_retains_source(tmp_path, kind):
    sink = DurableClickHouse()
    loader = make_loader(tmp_path, sink)
    path = write_source(loader, kind, [{"order_id": "missing-time", "price_scaled": 1_001_500}])
    assert not replay(loader, kind, path)
    assert path.exists()
    assert not sink.tables
    assert not sink.markers


@pytest.mark.parametrize(
    "table", ["market_data", "orders", "trades", "fills", "risk_log", "pnl_snapshots", "latency_spans"]
)
def test_replay_formatter_refuses_missing_timestamp(monkeypatch, table):
    context = replay_content_hash.set("same-content")
    try:
        with pytest.raises(ValueError, match="persisted timestamp"):
            _TABLE_FORMATTERS[table][1]([{}])
    finally:
        replay_content_hash.reset(context)
    assert replay_content_hash.get() is None


PROCESS_BOUNDARIES = [
    "before_lookup",
    "after_lookup",
    "before_insert",
    "after_first_block",
    "after_insert",
    "before_marker",
    "after_marker",
    "before_archive_link",
    "after_archive_link",
    "before_archive_fsync",
    "after_archive_fsync",
    "before_archive_unlink",
    "after_archive_unlink",
]


def _crash_replay_process(directory, kind, path, boundary):
    directory = Path(directory)
    sink = DurableClickHouse(block_rows=1)
    loader = make_loader(directory, sink)
    state_path = directory / "durable-sink.json"

    def checkpoint(name):
        if boundary == name:
            os._exit(79)

    def persist():
        state_path.write_text(
            json.dumps(
                {
                    "tables": sink.tables,
                    "markers": sorted(sink.markers),
                    "block_ids": sink.block_ids,
                    "insert_calls": sink.insert_calls,
                }
            )
        )

    command = sink.command
    insert = sink.insert

    def command_with_crash(*args, **kwargs):
        checkpoint("before_lookup")
        result = command(*args, **kwargs)
        checkpoint("after_lookup")
        return result

    def insert_with_crash(table, data, **kwargs):
        marker = table == "hft._wal_dedup"
        checkpoint("before_marker" if marker else "before_insert")
        try:
            insert(table, data, **kwargs)
        except ProcessCrash:
            persist()
            os._exit(79)
        persist()
        checkpoint("after_marker" if marker else "after_insert")

    sink.command = command_with_crash
    sink.insert = insert_with_crash
    if boundary == "after_first_block":
        sink.failures = {1: "crash_after_first_block"}

    archive = _loader_wal._archive_without_overwrite

    def archive_with_crash(source, destination):
        with pytest.MonkeyPatch.context() as patch:
            for name in ("link", "fsync", "unlink"):
                primitive = getattr(_loader_wal.os, name)

                def interrupt(*args, primitive=primitive, name=name):
                    checkpoint(f"before_archive_{name}")
                    result = primitive(*args)
                    checkpoint(f"after_archive_{name}")
                    return result

                patch.setattr(_loader_wal.os, name, interrupt)
            archive(source, destination)

    _loader_wal._archive_without_overwrite = archive_with_crash
    try:
        replay(loader, kind, path)
    finally:
        os._exit(80)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("boundary", PROCESS_BOUNDARIES)
def test_replay_after_process_exit_at_each_boundary_stores_rows_once(tmp_path, kind, boundary):
    sink = DurableClickHouse(block_rows=1)
    loader = make_loader(tmp_path, sink)
    path = write_source(loader, kind)
    state_path = tmp_path / "durable-sink.json"
    process = multiprocessing.get_context("spawn").Process(
        target=_crash_replay_process, args=(str(tmp_path), kind, str(path), boundary)
    )
    process.start()
    try:
        process.join(timeout=10)
        assert process.exitcode == 79
    finally:
        if process.is_alive():
            process.terminate()
            process.join(timeout=5)
    if state_path.exists():
        state = json.loads(state_path.read_text())
        sink.tables = state["tables"]
        sink.markers = {tuple(marker) for marker in state["markers"]}
        sink.block_ids = state["block_ids"]
        sink.insert_calls = state["insert_calls"]
    assert path.exists() or (Path(loader.archive_dir) / path.name).exists()
    restarted = make_loader(tmp_path, sink)
    if path.exists():
        assert replay(restarted, kind, path)
    assert stored_ids(sink) == EXPECTED_IDS
    assert_archived(restarted, path)


def test_formatter_without_replay_uses_current_time_for_missing_timestamp(monkeypatch):
    monkeypatch.setattr(_loader_batch.timebase, "now_ns", lambda: 1_700_000_000_000_000_000)
    cols, data = _loader_batch.format_orders([{"order_id": "direct", "price_scaled": 1_001_500}])
    assert data[0][cols.index("ingest_ts")] == 1_700_000_000_000_000_000
    assert data[0][cols.index("price_scaled")] == 1_001_500
