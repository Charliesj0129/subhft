"""Decision logic and SQL of scripts/sync_market_data_archive.py, with mocked ClickHouse clients.

No test contacts a ClickHouse server or the production host (the parse test runs only the
local `clickhouse format` parser): every client is an in-memory fake
and the module's subprocess entry points are replaced by functions that fail the test if reached.
"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "sync_market_data_archive.py"


def _load():
    spec = importlib.util.spec_from_file_location("sync_market_data_archive", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


sync = _load()

PARTITION = "20261210"
STAGE = f"hft.market_data_sync_stage_{PARTITION}"
COLUMNS = ["symbol", "exch_ts", "ingest_ts", "price_scaled", "volume", "seq_no", "instrument_type"]
SOURCE = (37_200_000, "123456789")


@pytest.fixture(autouse=True)
def _no_subprocess(monkeypatch):
    """Any real transport call is a test failure: these tests must never reach a server."""

    def _boom(*_args, **_kwargs):
        raise AssertionError("a test reached a real ClickHouse transport")

    monkeypatch.setattr(sync, "_run_query", _boom)
    monkeypatch.setattr(sync.subprocess, "run", _boom)
    monkeypatch.setattr(sync.subprocess, "Popen", _boom)


class FakeLocal:
    """Local ClickHouse: answers digests from state, records every statement in order."""

    def __init__(self, *, before, after=None, staged=SOURCE, stage_exists=False, stage_keys=None, insert_error=None):
        self.before = before
        self.after = after if after is not None else SOURCE
        self.staged = staged
        self.stage_exists = stage_exists
        self.stage_keys = stage_keys if stage_keys is not None else staged[0]
        self.insert_error = insert_error
        self.inserted = False
        self.sql: list[str] = []

    def query(self, sql, *, timeout=180):
        self.sql.append(sql)
        if sql.startswith("EXISTS TABLE"):
            return "1\n" if self.stage_exists else "0\n"
        if sql.startswith(f"INSERT INTO {sync.TABLE} "):
            if self.insert_error is not None:
                self.inserted = True  # blocks may have landed before the failure
                raise self.insert_error
            self.inserted = True
            return ""
        if "uniqExact(" in sql and f"FROM {STAGE} " in sql:
            return f"{self.staged[0]}\t{self.stage_keys}\n"
        if "HAVING n > 1" in sql and f"FROM {STAGE} " in sql:
            return "TMFL6\t1765350000000000000\t1765350000000100000\t0\t2\n"
        if sql.startswith(("CREATE TABLE", "DROP TABLE")):
            return ""
        if sql.startswith("SELECT count()") and f"FROM {STAGE} " in sql:
            return "{}\t{}\n".format(*self.staged)
        if sql.startswith("SELECT count()") and f"FROM {sync.TABLE} WHERE" in sql:
            rows, digest = self.after if self.inserted else self.before
            return f"{rows}\t{digest}\n"
        raise AssertionError(f"unexpected local SQL: {sql}")


class FakeRemote:
    def __init__(self, digest=SOURCE):
        self.digest = digest
        self.sql: list[str] = []

    def query(self, sql, *, timeout=180):
        sync._assert_read_only(sql)  # the production client contract
        self.sql.append(sql)
        return "{}\t{}\n".format(*self.digest)


class FakeStream:
    def __init__(self, error=None):
        self.calls: list[tuple[str, str]] = []
        self.error = error

    def __call__(self, select_sql, insert_sql):
        self.calls.append((select_sql, insert_sql))
        if self.error is not None:
            raise self.error


def _run(local, *, remote=None, stream=None, repair_partial=False):
    return sync.transfer_partition(
        partition=PARTITION,
        columns=COLUMNS,
        remote=remote or FakeRemote(),
        local=local,
        stream=stream or FakeStream(),
        repair_partial=repair_partial,
    )


def _main_table_writes(local):
    return [q for q in local.sql if q.startswith(f"INSERT INTO {sync.TABLE} ")]


def _assert_never_destructive(local):
    """No statement may delete or rewrite archive rows; DROP may only target the staging table."""
    for q in local.sql:
        upper = q.upper()
        for word in ("ALTER", "DELETE", "TRUNCATE", "DROP PARTITION", "OPTIMIZE", "REPLACE"):
            assert word not in upper, q
        if upper.startswith("DROP"):
            assert q == f"DROP TABLE {STAGE}", q


# --- decision logic ----------------------------------------------------------------------------


def test_fully_matching_partition_is_skipped_without_any_write():
    local = FakeLocal(before=SOURCE)
    stream = FakeStream()

    result = _run(local, stream=stream)

    assert result["status"] == "already_synced"
    assert result["local_rows"] == SOURCE[0]
    assert stream.calls == []
    assert not any(q.startswith(("CREATE", "INSERT", "DROP")) for q in local.sql)


def test_partial_local_partition_is_flagged_with_exact_remediation_and_nothing_written():
    local = FakeLocal(before=(8_400_000, "999"))
    stream = FakeStream()

    with pytest.raises(sync.PartialPartitionError) as info:
        _run(local, stream=stream)

    message = str(info.value)
    assert "PARTIAL" in message and "8,400,000" in message and "37,200,000" in message
    assert info.value.remediation == (
        f"uv run python scripts/sync_market_data_archive.py --partitions {PARTITION} --sync --repair-partial"
    )
    assert info.value.remediation in message
    assert stream.calls == []
    assert not any(q.startswith(("CREATE", "INSERT", "DROP")) for q in local.sql)


def test_same_count_different_digest_is_flagged_and_not_repairable_by_insert():
    local = FakeLocal(before=(SOURCE[0], "different"))

    with pytest.raises(sync.PartialPartitionError) as info:
        _run(local, repair_partial=True)

    assert "manual inspection required" in info.value.remediation
    assert not any(q.startswith(("CREATE", "INSERT", "DROP")) for q in local.sql)


def test_local_surplus_is_flagged_even_with_repair_partial():
    local = FakeLocal(before=(SOURCE[0] + 2, "x"))

    with pytest.raises(sync.PartialPartitionError):
        _run(local, repair_partial=True)

    assert _main_table_writes(local) == []


def test_missing_partition_stages_verifies_inserts_by_anti_join_then_drops_stage():
    local = FakeLocal(before=(0, "0"))
    stream = FakeStream()

    result = _run(local, stream=stream)

    assert result["status"] == "inserted"
    assert result["inserted_rows"] == SOURCE[0]
    assert result["staging_dropped"] == STAGE
    # The stream writes into the staging table only, never into hft.market_data.
    assert len(stream.calls) == 1
    select_sql, insert_sql = stream.calls[0]
    assert select_sql.startswith("SELECT symbol, exch_ts")
    assert f"= {int(PARTITION)} FORMAT Native" in select_sql
    assert insert_sql == f"INSERT INTO {STAGE} ({', '.join(COLUMNS)}) FORMAT Native"
    # Order: exists check -> create stage -> verify stage -> anti-join insert -> verify -> drop stage.
    kinds = [q.split(" ")[0] + (" stage" if STAGE in q and q.startswith("SELECT") else "") for q in local.sql]
    assert kinds == ["SELECT", "EXISTS", "CREATE", "SELECT stage", "INSERT", "SELECT", "DROP"]
    assert local.sql[2] == f"CREATE TABLE {STAGE} AS {sync.TABLE} ENGINE = MergeTree ORDER BY tuple()"
    assert local.sql[-1] == f"DROP TABLE {STAGE}"
    _assert_never_destructive(local)


def test_missing_key_insert_uses_anti_join_on_the_four_key_columns():
    local = FakeLocal(before=(8_400_000, "999"))

    result = _run(local, repair_partial=True)

    assert result["status"] == "inserted"
    assert result["inserted_rows"] == SOURCE[0] - 8_400_000
    (insert,) = _main_table_writes(local)
    expected = (
        f"INSERT INTO hft.market_data ({', '.join(COLUMNS)}) "
        f"SELECT {', '.join('s.' + c for c in COLUMNS)} FROM {STAGE} AS s "
        "LEFT ANTI JOIN (SELECT symbol, exch_ts, ingest_ts, seq_no FROM hft.market_data "
        f"WHERE toYYYYMMDD(toDateTime(ingest_ts / 1000000000)) = {int(PARTITION)}) AS l "
        "ON s.symbol = l.symbol AND s.exch_ts = l.exch_ts AND s.ingest_ts = l.ingest_ts AND s.seq_no = l.seq_no"
    )
    assert insert == expected
    _assert_never_destructive(local)


def test_anti_join_refuses_a_column_list_without_the_key():
    with pytest.raises(sync.SyncError, match="anti-join key"):
        sync._missing_key_insert_sql(STAGE, PARTITION, ["symbol", "exch_ts", "ingest_ts"])


def test_staging_verification_failure_keeps_stage_and_never_inserts():
    local = FakeLocal(before=(0, "0"), staged=(8_400_000, "999"))

    with pytest.raises(sync.StagingVerificationError) as info:
        _run(local)

    assert info.value.staging_table == STAGE
    assert STAGE in str(info.value)
    assert _main_table_writes(local) == []
    assert not any(q.startswith("DROP") for q in local.sql)


def test_interrupted_stream_keeps_stage_and_never_inserts():
    local = FakeLocal(before=(0, "0"))
    stream = FakeStream(error=sync.SyncError("remote SELECT failed (exit 255): connection reset"))

    with pytest.raises(sync.StagingVerificationError) as info:
        _run(local, stream=stream)

    assert info.value.staging_table == STAGE
    assert "connection reset" in str(info.value)
    assert _main_table_writes(local) == []
    assert not any(q.startswith("DROP") for q in local.sql)


def test_post_insert_mismatch_keeps_stage_and_deletes_nothing():
    local = FakeLocal(before=(8_400_000, "999"), after=(37_199_998, "777"))

    with pytest.raises(sync.SyncError) as info:
        _run(local, repair_partial=True)

    assert "post-insert verification FAILED" in str(info.value)
    assert info.value.staging_table == STAGE
    assert not any(q.startswith("DROP") for q in local.sql)
    _assert_never_destructive(local)


def test_leftover_staging_table_is_refused_before_any_write():
    local = FakeLocal(before=(0, "0"), stage_exists=True)
    stream = FakeStream()

    with pytest.raises(sync.SyncError) as info:
        _run(local, stream=stream)

    assert info.value.staging_table == STAGE
    assert f"DROP TABLE {STAGE}" in str(info.value)
    assert stream.calls == []
    assert not any(q.startswith(("CREATE", "INSERT", "DROP")) for q in local.sql)


def test_empty_source_partition_is_an_error():
    local = FakeLocal(before=(0, "0"))

    with pytest.raises(sync.SyncError, match="no rows on the remote"):
        _run(local, remote=FakeRemote(digest=(0, "0")))

    assert local.sql == []


@pytest.mark.parametrize("bad", ["2026121", "20261210; DROP TABLE x", "abcdefgh", "202612100"])
def test_partition_ids_are_validated_before_reaching_sql(bad):
    local = FakeLocal(before=(0, "0"))
    remote = FakeRemote()

    with pytest.raises(sync.SyncError, match="invalid partition"):
        sync.transfer_partition(partition=bad, columns=COLUMNS, remote=remote, local=local, stream=FakeStream())

    assert local.sql == [] and remote.sql == []


# --- read-only remote guarantee ------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO hft.market_data VALUES (1)",
        "  create table x (a Int8) ENGINE = Memory",
        "ALTER TABLE hft.market_data DROP PARTITION '20261210'",
        "SELECT 1; DROP TABLE hft.market_data",
        "EXISTS TABLE hft.market_data",
    ],
)
def test_remote_client_rejects_anything_but_a_single_select(sql):
    client = sync.CliClient(("ssh", "host"), read_only=True)

    with pytest.raises(sync.SyncError, match="refusing non-SELECT"):
        client.query(sql)


def test_remote_client_passes_selects_through(monkeypatch):
    seen = []
    monkeypatch.setattr(sync, "_run_query", lambda argv, sql, timeout=180: seen.append((argv, sql)) or "ok")
    client = sync.CliClient(("ssh", "host"), read_only=True)

    assert client.query("SELECT 1 FORMAT TSV") == "ok"
    assert seen == [(("ssh", "host"), "SELECT 1 FORMAT TSV")]


def test_main_builds_a_read_only_remote_client():
    args = sync._build_parser().parse_args([])

    local, remote, _stream = sync._make_clients(args, "user@host")

    assert remote.read_only is True
    assert remote.argv[0] == "ssh"
    assert local.read_only is False


def test_native_stream_refuses_a_non_select_before_spawning():
    stream = sync._native_stream(["ssh", "host"], ["docker"])

    # _no_subprocess makes Popen raise AssertionError, so reaching it would fail differently.
    with pytest.raises(sync.SyncError, match="refusing non-SELECT"):
        stream("INSERT INTO hft.market_data FORMAT Native", "INSERT INTO x FORMAT Native")


# --- CLI: dry-run default and partial reporting ---------------------------------------------------


class InventoryClient:
    def __init__(self, parts, *, remote):
        self.parts = parts
        self.remote = remote
        self.sql: list[str] = []

    def query(self, sql, *, timeout=180):
        if self.remote:
            sync._assert_read_only(sql)
        self.sql.append(sql)
        if "FROM system.parts" in sql:
            suffix = "\t2027-06-01 00:00:00" if self.remote else ""
            return "".join(f"{p}\t{rows}{suffix}\n" for p, rows in self.parts.items())
        if "FROM system.columns" in sql:
            return "\n".join(COLUMNS) + "\n"
        raise AssertionError(f"dry run issued a data statement: {sql}")


def _patch_clients(monkeypatch, local_parts, remote_parts):
    local = InventoryClient(local_parts, remote=False)
    remote = InventoryClient(remote_parts, remote=True)
    stream = FakeStream()
    monkeypatch.setattr(sync, "_make_clients", lambda args, host: (local, remote, stream))
    return local, remote, stream


def test_dry_run_is_default_and_reports_partial_partition_as_error(monkeypatch, capsys):
    local, remote, stream = _patch_clients(
        monkeypatch,
        local_parts={"20261209": 30_000_000, PARTITION: 8_400_000},
        remote_parts={"20261209": 30_000_000, PARTITION: 37_200_000, "20261211": 1_000},
    )

    code = sync.main(["--remote", "user@host"])

    out = capsys.readouterr()
    assert code == 1
    assert "ERROR: PARTIAL LOCAL PARTITIONS (1)" in out.out
    assert f"error: partition {PARTITION} is PARTIAL locally" in out.err
    assert f"--partitions {PARTITION} --sync --repair-partial" in out.err
    assert "DRY RUN. 1 partition(s) would transfer: ['20261211']" in out.out
    assert stream.calls == []
    assert all(q.startswith("SELECT") for q in local.sql + remote.sql)


def test_dry_run_with_repair_partial_plans_the_partial_partition_without_writing(monkeypatch, capsys):
    local, remote, stream = _patch_clients(
        monkeypatch,
        local_parts={PARTITION: 8_400_000},
        remote_parts={PARTITION: 37_200_000},
    )

    code = sync.main(["--remote", "user@host", "--repair-partial"])

    out = capsys.readouterr()
    assert code == 0
    assert f"DRY RUN. 1 partition(s) would transfer: ['{PARTITION}']" in out.out
    assert stream.calls == []
    assert all(q.startswith("SELECT") for q in local.sql)


def test_dry_run_with_everything_matching_exits_zero(monkeypatch, capsys):
    _patch_clients(monkeypatch, local_parts={PARTITION: 5}, remote_parts={PARTITION: 5})

    code = sync.main(["--remote", "user@host"])

    out = capsys.readouterr()
    assert code == 0
    assert "PARTIAL LOCAL PARTITIONS: none" in out.out
    assert out.err == ""


def test_local_surplus_remediation_does_not_suggest_an_insert():
    entry = {"partition": PARTITION, "local_rows": 10, "remote_rows": 8, "delta": -2}

    text = sync.partial_remediation(entry)

    assert "--repair-partial" not in text
    assert "not repairable" in text


def test_sync_failure_reports_staging_table_in_json(monkeypatch, capsys):
    local = InventoryClient({}, remote=False)
    remote = InventoryClient({PARTITION: 37_200_000}, remote=True)
    monkeypatch.setattr(sync, "_make_clients", lambda args, host: (local, remote, FakeStream()))

    def _fail(**kwargs):
        assert kwargs["repair_partial"] is False
        raise sync.StagingVerificationError("staging verification FAILED", staging_table=STAGE)

    monkeypatch.setattr(sync, "transfer_partition", _fail)

    code = sync.main(["--remote", "user@host", "--sync", "--partitions", PARTITION])

    out = capsys.readouterr()
    assert code == 1
    assert f'"staging_table": "{STAGE}"' in out.out
    assert "FAILED" in out.err


# ── Every generated statement parses on a real ClickHouse parser ───────────
# The fakes above match SQL by prefix, so a statement ClickHouse would reject could
# still pass. `clickhouse format` parses without a server; skipped when absent.

_CH = shutil.which("clickhouse")
# Captured at import, before the autouse guard replaces subprocess.Popen; used only to run
# the local parser binary, never a ClickHouse client or server.
_REAL_POPEN = subprocess.Popen


def _ch_format(sql: str) -> tuple[int, str]:
    assert _CH is not None
    with _REAL_POPEN(
        [_CH, "format"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    ) as proc:
        _out, err = proc.communicate(sql, timeout=20)
    return proc.returncode, err


@pytest.mark.skipif(_CH is None, reason="clickhouse binary not installed")
def test_every_statement_of_a_transfer_parses_with_clickhouse_format():
    local = FakeLocal(before=(0, "0"))
    remote = FakeRemote()
    stream = FakeStream()
    _run(local, remote=remote, stream=stream)
    statements = [*local.sql, *remote.sql, *(sql for call in stream.calls for sql in call)]
    assert any("ANTI JOIN" in sql for sql in statements)
    for sql in statements:
        returncode, err = _ch_format(sql)
        assert returncode == 0, (sql, err.splitlines()[:3])


# --- review fixes: non-atomic insert, leftover staging, key uniqueness ---------------------------


def test_final_insert_failure_raises_with_staging_table_on_timeout():
    local = FakeLocal(
        before=(8_400_000, "999"), insert_error=sync.subprocess.TimeoutExpired(cmd="clickhouse-client", timeout=1800)
    )

    with pytest.raises(sync.SyncError) as info:
        _run(local, repair_partial=True)

    assert info.value.staging_table == STAGE
    assert "not atomic" in str(info.value)
    assert info.value.remediation == (
        f"DROP TABLE {STAGE}; uv run python scripts/sync_market_data_archive.py "
        f"--partitions {PARTITION} --sync --repair-partial"
    )
    assert not any(q.startswith("DROP") for q in local.sql)
    _assert_never_destructive(local)


def test_final_insert_failure_raises_with_staging_table_on_client_error():
    local = FakeLocal(before=(0, "0"), insert_error=sync.SyncError("query failed (exit 210): connection refused"))

    with pytest.raises(sync.SyncError) as info:
        _run(local)

    assert info.value.staging_table == STAGE
    assert "connection refused" in str(info.value)
    assert "converges" in str(info.value)
    assert not any(q.startswith("DROP") for q in local.sql)


def test_leftover_staging_is_reported_when_partition_already_matches():
    local = FakeLocal(before=SOURCE, stage_exists=True)
    stream = FakeStream()

    with pytest.raises(sync.SyncError) as info:
        _run(local, stream=stream)

    assert info.value.staging_table == STAGE
    assert info.value.remediation == f"DROP TABLE {STAGE}"
    assert "already matches" in str(info.value) and "leftover staging table" in str(info.value)
    assert stream.calls == []
    assert not any(q.startswith(("CREATE", "INSERT", "DROP")) for q in local.sql)


def test_non_unique_staged_keys_refuse_insert_when_local_rows_exist():
    local = FakeLocal(before=(8_400_000, "999"), stage_keys=SOURCE[0] - 3)

    with pytest.raises(sync.StagingVerificationError) as info:
        _run(local, repair_partial=True)

    message = str(info.value)
    assert info.value.staging_table == STAGE
    assert "NOT unique" in message and "3 duplicates" in message
    assert "seq_no may be 0" in message
    assert "TMFL6\t1765350000000000000\t1765350000000100000\t0\t2" in message
    assert _main_table_writes(local) == []
    assert not any(q.startswith("DROP") for q in local.sql)
    (uniq,) = [q for q in local.sql if "uniqExact(" in q]
    assert uniq == (
        f"SELECT count() AS rows, uniqExact(symbol, exch_ts, ingest_ts, seq_no) AS keys FROM {STAGE} FORMAT TSV"
    )


def test_non_unique_staged_keys_allowed_when_partition_missing_locally():
    # With no local rows the anti-join filters nothing, so duplicates in the source copy over
    # faithfully and the post-insert digest still proves the result.
    local = FakeLocal(before=(0, "0"), stage_keys=SOURCE[0] - 3)

    result = _run(local)

    assert result["status"] == "inserted"
    assert not any("uniqExact(" in q for q in local.sql)


def test_post_insert_mismatch_message_mentions_non_unique_key():
    local = FakeLocal(before=(8_400_000, "999"), after=(37_199_998, "777"))

    with pytest.raises(sync.SyncError) as info:
        _run(local, repair_partial=True)

    assert "is not unique" in str(info.value)
    assert "seq_no 0" in str(info.value)


@pytest.mark.skipif(_CH is None, reason="clickhouse binary not installed")
def test_every_statement_of_a_repair_parses_with_clickhouse_format():
    local = FakeLocal(before=(8_400_000, "999"), stage_keys=SOURCE[0] - 3)
    remote = FakeRemote()
    with pytest.raises(sync.StagingVerificationError):
        _run(local, remote=remote, repair_partial=True)
    statements = [*local.sql, *remote.sql]
    assert any("uniqExact(" in sql for sql in statements)
    assert any("HAVING n > 1" in sql for sql in statements)
    for sql in statements:
        returncode, err = _ch_format(sql)
        assert returncode == 0, (sql, err.splitlines()[:3])
