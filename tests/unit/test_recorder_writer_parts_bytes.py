"""The ClickHouse heartbeat thread samples system log table sizes into clickhouse_table_parts_bytes."""

from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from prometheus_client import REGISTRY, generate_latest

from hft_platform.recorder import writer as writer_module
from hft_platform.recorder.writer import DataWriter

LOG_TABLES = ("trace_log", "text_log", "part_log", "query_log")


def rows(**sizes: int) -> SimpleNamespace:
    return SimpleNamespace(result_rows=[("system", table, size) for table, size in sizes.items()])


def exported(writer: DataWriter) -> dict[tuple[str, str], float]:
    return {
        (sample.labels["database"], sample.labels["table"]): sample.value
        for metric in writer.metrics.clickhouse_table_parts_bytes.collect()
        for sample in metric.samples
    }


def interval_elapsed(writer: DataWriter) -> None:
    writer._last_parts_sample_mono -= writer._parts_sample_interval_s + 1.0


@pytest.fixture()
def writer(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_CLICKHOUSE_ENABLED", "1")
    monkeypatch.delenv("HFT_CH_PARTS_SAMPLE_INTERVAL_S", raising=False)
    w = DataWriter(wal_dir=str(tmp_path))
    w.connected = True
    w.ch_enabled = True
    w.ch_client = MagicMock()
    w.ch_client.query.return_value = rows(trace_log=111, text_log=222, part_log=333, query_log=444)
    assert w.metrics is not None
    w.metrics.clickhouse_table_parts_bytes.clear()
    w.metrics.clickhouse_connection_health.set(1)
    return w


def test_sample_interval_defaults_to_five_minutes(writer):
    assert writer._parts_sample_interval_s == 300.0


def test_sample_interval_is_read_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_CH_PARTS_SAMPLE_INTERVAL_S", "42")
    assert DataWriter(wal_dir=str(tmp_path))._parts_sample_interval_s == 42.0


def test_heartbeat_sets_the_gauge_from_system_parts_rows(writer):
    assert writer._do_heartbeat_check() is True

    assert exported(writer) == {
        ("system", "trace_log"): 111.0,
        ("system", "text_log"): 222.0,
        ("system", "part_log"): 333.0,
        ("system", "query_log"): 444.0,
    }


def test_the_series_is_exposed_with_database_and_table_labels(writer):
    writer._do_heartbeat_check()

    text = generate_latest(REGISTRY).decode()

    assert 'clickhouse_table_parts_bytes{database="system",table="trace_log"} 111.0' in text
    assert 'clickhouse_table_parts_bytes{database="system",table="query_log"} 444.0' in text


def test_the_query_sums_active_parts_of_the_four_system_log_tables(writer):
    writer._do_heartbeat_check()

    (sql,), _ = writer.ch_client.query.call_args
    assert "sum(bytes_on_disk)" in sql
    assert "FROM system.parts" in sql
    assert "WHERE active" in sql
    assert "database = 'system'" in sql
    assert "GROUP BY database, table" in sql
    assert all(f"'{table}'" in sql for table in LOG_TABLES)


def test_the_query_names_every_sampled_table():
    assert writer_module._SYSTEM_LOG_TABLES == LOG_TABLES
    assert all(f"'{table}'" in writer_module._PARTS_BYTES_SQL for table in writer_module._SYSTEM_LOG_TABLES)


def test_a_table_with_no_row_is_exported_as_zero(writer):
    writer.ch_client.query.return_value = rows(trace_log=111)

    writer._do_heartbeat_check()

    assert exported(writer) == {
        ("system", "trace_log"): 111.0,
        ("system", "text_log"): 0.0,
        ("system", "part_log"): 0.0,
        ("system", "query_log"): 0.0,
    }


def test_an_empty_result_exports_zero_for_all_four_tables(writer):
    writer.ch_client.query.return_value = rows()

    writer._do_heartbeat_check()

    assert exported(writer) == {("system", table): 0.0 for table in LOG_TABLES}


def test_a_table_that_disappears_between_samples_returns_to_zero(writer):
    writer._do_heartbeat_check()
    writer.ch_client.query.return_value = rows(trace_log=5)
    interval_elapsed(writer)

    writer._do_heartbeat_check()

    assert exported(writer) == {
        ("system", "trace_log"): 5.0,
        ("system", "text_log"): 0.0,
        ("system", "part_log"): 0.0,
        ("system", "query_log"): 0.0,
    }


def test_rows_for_other_tables_are_not_exported(writer):
    writer.ch_client.query.return_value = SimpleNamespace(
        result_rows=[("system", "trace_log", 7), ("hft", "market_data", 999), ("system", "metric_log", 5)]
    )

    writer._do_heartbeat_check()

    assert set(exported(writer)) == {("system", table) for table in LOG_TABLES}
    assert exported(writer)[("system", "trace_log")] == 7.0


def test_two_heartbeats_inside_the_interval_run_one_query(writer):
    assert writer._do_heartbeat_check() is True
    assert writer._do_heartbeat_check() is True

    assert writer.ch_client.query.call_count == 1
    assert writer.ch_client.command.call_count == 2


def test_a_heartbeat_after_the_interval_queries_again(writer):
    writer._do_heartbeat_check()
    interval_elapsed(writer)

    writer._do_heartbeat_check()

    assert writer.ch_client.query.call_count == 2


def test_a_zero_interval_samples_on_every_heartbeat(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_CLICKHOUSE_ENABLED", "1")
    monkeypatch.setenv("HFT_CH_PARTS_SAMPLE_INTERVAL_S", "0")
    w = DataWriter(wal_dir=str(tmp_path))
    w.ch_client = MagicMock()
    w.ch_client.query.return_value = rows()

    w._do_heartbeat_check()
    w._do_heartbeat_check()

    assert w.ch_client.query.call_count == 2


def test_the_query_runs_while_holding_the_heartbeat_lock(writer):
    held: list[bool] = []

    def query(sql):
        held.append(writer._ch_heartbeat_lock.locked())
        return rows(trace_log=1)

    writer.ch_client.query.side_effect = query

    writer._do_heartbeat_check()

    assert held == [True]


def test_a_failing_sample_keeps_previous_values_and_leaves_the_connection_alone(writer):
    writer._do_heartbeat_check()
    before = exported(writer)
    client = writer.ch_client
    writer.ch_client.query.side_effect = RuntimeError("system.parts is unreachable")
    interval_elapsed(writer)

    with patch.object(writer, "_schedule_reconnect") as schedule_reconnect:
        healthy = writer._do_heartbeat_check()

    assert healthy is True
    assert exported(writer) == before
    schedule_reconnect.assert_not_called()
    assert writer.connected is True
    assert writer.ch_client is client
    assert writer.metrics.clickhouse_connection_health._value.get() == 1


def test_a_failing_sample_still_runs_the_select_one_heartbeat(writer):
    writer.ch_client.query.side_effect = RuntimeError("boom")

    assert writer._do_heartbeat_check() is True

    writer.ch_client.command.assert_called_once_with("SELECT 1")


def test_a_failing_sample_warns_once_per_interval(writer):
    writer.ch_client.query.side_effect = RuntimeError("boom")

    with patch.object(writer_module, "logger") as log:
        writer._do_heartbeat_check()
        writer._do_heartbeat_check()
        writer._do_heartbeat_check()

    assert writer.ch_client.query.call_count == 1
    assert log.warning.call_count == 1
    assert "boom" in str(log.warning.call_args)


def test_a_failed_heartbeat_does_not_sample(writer):
    writer.ch_client.command.side_effect = RuntimeError("connection reset")

    assert writer._do_heartbeat_check() is False

    writer.ch_client.query.assert_not_called()


def test_a_writer_without_metrics_heartbeats_without_querying(writer):
    writer.metrics = None

    assert writer._do_heartbeat_check() is True

    writer.ch_client.query.assert_not_called()
    writer.ch_client.command.assert_called_once_with("SELECT 1")


def test_the_heartbeat_thread_does_the_sampling(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_CLICKHOUSE_ENABLED", "1")
    monkeypatch.setenv("HFT_CH_HEARTBEAT_INTERVAL_S", "0.01")
    w = DataWriter(wal_dir=str(tmp_path))
    w.connected = True
    w.ch_enabled = True
    w.ch_client = MagicMock()
    sampled = threading.Event()
    thread_names: list[str] = []

    def query(sql):
        thread_names.append(threading.current_thread().name)
        sampled.set()
        return rows(trace_log=1)

    w.ch_client.query.side_effect = query
    w._start_heartbeat_thread()
    try:
        assert sampled.wait(timeout=5.0)
    finally:
        w._heartbeat_running = False
        w._heartbeat_thread.join(timeout=5.0)

    assert thread_names == ["clickhouse-heartbeat"]
