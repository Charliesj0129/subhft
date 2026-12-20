"""Coverage tests for hft_platform.cli._ops: diag, contracts status, strat test, recorder status, ops commands."""

from __future__ import annotations

import datetime
import json
import os
import types
import urllib.request
from argparse import Namespace
from types import SimpleNamespace

import pytest

from hft_platform.cli import _ops
from hft_platform.contracts.strategy import Side
from hft_platform.ops.flatten_gate import FlattenRequest, FlattenStatus

DASH = "—"


@pytest.fixture()
def diag_fakes(monkeypatch):
    records = [{"ts_ns": 3, "stage": "a"}, {"ts_ns": 1, "stage": "b"}, {"ts_ns": 2, "stage": "c"}]
    calls: dict[str, tuple] = {}

    def load_traces(path):
        calls["load_traces"] = (path,)
        return list(records)

    def filter_traces(rows, trace_id=None, stage=None):
        calls["filter_traces"] = (trace_id, stage)
        return rows

    monkeypatch.setattr("hft_platform.diagnostics.replay.load_traces", load_traces)
    monkeypatch.setattr("hft_platform.diagnostics.replay.filter_traces", filter_traces)
    monkeypatch.setattr("hft_platform.diagnostics.replay.summarize_trace", lambda rows: {"count": len(list(rows))})
    monkeypatch.setattr("hft_platform.diagnostics.replay.build_timeline", lambda rows: {"timeline": len(list(rows))})
    monkeypatch.setattr("hft_platform.diagnostics.replay.render_timeline_markdown", lambda payload: "# timeline md")
    return SimpleNamespace(records=records, calls=calls)


def _diag_args(**overrides) -> Namespace:
    values = {
        "trace_file": "traces.jsonl",
        "trace_id": None,
        "stage": None,
        "timeline": False,
        "timeline_format": "json",
        "out": None,
        "limit": 20,
    }
    values.update(overrides)
    return Namespace(**values)


def test_diag_markdown_timeline_without_out_path_only_prints(diag_fakes, tmp_path, capsys):
    _ops.cmd_diag(_diag_args(timeline=True, timeline_format="MD"))

    assert capsys.readouterr().out == "# timeline md\n"
    assert list(tmp_path.iterdir()) == []


def test_diag_markdown_timeline_with_out_path_writes_the_file(diag_fakes, tmp_path, capsys):
    out_path = tmp_path / "timeline.md"

    _ops.cmd_diag(_diag_args(timeline=True, timeline_format="md", out=str(out_path)))

    assert out_path.read_text(encoding="utf-8") == "# timeline md"
    assert capsys.readouterr().out == "# timeline md\n"


def test_diag_non_positive_limit_prints_the_summary_without_records(diag_fakes, capsys):
    _ops.cmd_diag(_diag_args(limit=-1, trace_id="t1", stage="risk"))

    out = capsys.readouterr().out
    assert json.loads(out) == {"count": 3}
    assert "Last records" not in out
    assert diag_fakes.calls["filter_traces"] == ("t1", "risk")


def test_diag_limit_prints_the_latest_records_in_timestamp_order(diag_fakes, capsys):
    _ops.cmd_diag(_diag_args(limit=2))

    lines = capsys.readouterr().out.splitlines()
    assert [json.loads(line) for line in lines[-2:]] == [{"ts_ns": 2, "stage": "c"}, {"ts_ns": 3, "stage": "a"}]


def _contracts_args(path, **overrides) -> Namespace:
    values = {"contracts": str(path), "stale_after_s": 3600.0, "status_file": ""}
    values.update(overrides)
    return Namespace(**values)


def _run_contracts(capsys, args):
    _ops.cmd_contracts_status(args)
    return json.loads(capsys.readouterr().out)


def test_contracts_status_without_updated_at_is_stale_with_unknown_age(tmp_path, capsys):
    path = tmp_path / "contracts.json"
    path.write_text(json.dumps({"cache_version": 3, "contracts": [1, 2, 3]}))

    payload = _run_contracts(capsys, _contracts_args(path))

    assert payload["updated_at"] is None
    assert payload["age_s"] is None
    assert payload["stale"] is True
    assert payload["cache_version"] == 3
    assert payload["contract_count"] == 3


def test_contracts_status_treats_a_naive_timestamp_as_utc(tmp_path, capsys):
    stamp = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) - datetime.timedelta(seconds=60)
    path = tmp_path / "contracts.json"
    path.write_text(json.dumps({"updated_at": stamp.isoformat(), "contracts": []}))

    payload = _run_contracts(capsys, _contracts_args(path))

    assert 50 <= payload["age_s"] < 600
    assert payload["stale"] is False


def test_contracts_status_with_an_unparseable_timestamp_has_unknown_age(tmp_path, capsys):
    path = tmp_path / "contracts.json"
    path.write_text(json.dumps({"updated_at": "last tuesday", "contracts": []}))

    payload = _run_contracts(capsys, _contracts_args(path))

    assert payload["age_s"] is None
    assert payload["stale"] is True


@pytest.mark.parametrize(("env_value", "expected"), [("120", 120.0), ("soon", 3600.0)])
def test_contracts_status_stale_threshold_comes_from_the_environment_when_numeric(
    tmp_path, monkeypatch, capsys, env_value, expected
):
    path = tmp_path / "contracts.json"
    path.write_text(json.dumps({"contracts": []}))
    monkeypatch.setenv("HFT_CONTRACT_REFRESH_S", env_value)

    payload = _run_contracts(capsys, _contracts_args(path))

    assert payload["stale_after_s"] == expected


def test_contracts_status_reports_a_missing_runtime_status_file_without_its_contents(tmp_path, capsys):
    path = tmp_path / "contracts.json"
    path.write_text(json.dumps({"contracts": []}))
    status = tmp_path / "status.json"

    payload = _run_contracts(capsys, _contracts_args(path, status_file=str(status)))

    assert payload["runtime_status_path"] == str(status)
    assert "runtime_status" not in payload
    assert "runtime_status_error" not in payload


def test_contracts_status_reports_a_corrupt_runtime_status_file(tmp_path, capsys):
    path = tmp_path / "contracts.json"
    path.write_text(json.dumps({"contracts": []}))
    status = tmp_path / "status.json"
    status.write_text("{not json")

    payload = _run_contracts(capsys, _contracts_args(path, status_file=str(status)))

    assert "runtime_status" not in payload
    assert payload["runtime_status_error"].startswith("Expecting property name")


def test_strat_test_prints_each_intent_built_through_the_default_intent_factory(tmp_path, monkeypatch, capsys):
    symbols_file = tmp_path / "symbols.yaml"
    symbols_file.write_text("symbols:\n  - code: '2330'\n    exchange: TSE\n    price_scale: 10000\n")
    built: list = []

    class IntentStrategy:
        def __init__(self, strategy_id: str) -> None:
            self.strategy_id = strategy_id

        def handle_event(self, ctx, event):
            intent = ctx.place_order(symbol=event.symbol, side=Side.BUY, price=990000, qty=1)
            built.append(intent)
            return [intent]

    module = types.SimpleNamespace(IntentStrategy=IntentStrategy)
    settings = {"symbols": ["2330"], "paths": {"symbols": str(symbols_file)}}
    monkeypatch.setattr(_ops, "load_settings", lambda: (settings, {}))
    monkeypatch.setattr(_ops, "import_module", lambda name: module)

    _ops.cmd_strat_test(Namespace(module="m", cls="IntentStrategy", strategy_id="s1", symbol=None))

    (intent,) = built
    assert (intent.intent_id, intent.timestamp_ns, intent.strategy_id, intent.symbol) == (1, 0, "s1", "2330")
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "Strategy emitted 1 intents."
    assert out[1] == f"- {intent}"


def test_backtest_unknown_subcommand_does_nothing(capsys):
    assert _ops.cmd_backtest(Namespace(backtest_cmd="other")) is None

    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "")


class _Response:
    def __init__(self, status: int) -> None:
        self.status = status


@pytest.fixture()
def recorder_env(tmp_path, monkeypatch):
    wal_dir = tmp_path / "wal"
    wal_dir.mkdir()
    for name in (
        "HFT_RECORDER_MODE",
        "HFT_BATCHER_MAX_BUFFER",
        "HFT_WAL_BATCH_MAX_ROWS",
        "HFT_WAL_DISK_MIN_MB",
        "HFT_WAL_DISK_PRESSURE_POLICY",
        "HFT_CLICKHOUSE_POOL_SIZE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HFT_CLICKHOUSE_PORT", "8124")
    pings: list[tuple[str, float]] = []
    status = {"value": 200}

    def fake_urlopen(url, timeout=None):
        pings.append((url, timeout))
        return _Response(status["value"])

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(os, "statvfs", lambda path: SimpleNamespace(f_frsize=1024, f_bavail=2 * 1024 * 1024))
    return SimpleNamespace(wal_dir=wal_dir, pings=pings, status=status)


def _recorder_args(env, **overrides) -> Namespace:
    values = {"wal_dir": str(env.wal_dir), "ck_host": "ck.example"}
    values.update(overrides)
    return Namespace(**values)


def test_recorder_status_summarises_wal_backlog_disk_and_clickhouse(recorder_env, capsys):
    (recorder_env.wal_dir / "big.wal").write_bytes(b"x" * (1024 * 1024 + 512 * 1024))
    (recorder_env.wal_dir / "mid.wal").write_bytes(b"x" * 2048)
    (recorder_env.wal_dir / "tiny.wal").write_bytes(b"x" * 10)
    (recorder_env.wal_dir / "notes.txt").write_bytes(b"x" * 100)
    (recorder_env.wal_dir / "folder.wal").mkdir()

    _ops.cmd_recorder_status(_recorder_args(recorder_env))

    out = capsys.readouterr().out
    assert out.startswith("WAL Status:\n  Mode:        direct (HFT_RECORDER_MODE=direct)\n")
    backlog = [line for line in out.splitlines() if line.startswith("  Backlog:")][0]
    assert backlog.startswith("  Backlog:     3 files (oldest: ")
    assert backlog.endswith("s ago, total: 1.5 MB)")
    assert f"  Disk guard:  500 MB min (policy=drop, free=2.0 GB) {DASH} OFF\n" in out
    assert "  Status:      ok (ck.example:8124)\n" in out
    assert "CK pool: 8 threads" in out
    assert recorder_env.pings == [("http://ck.example:8124/ping", 2.0)]


def test_recorder_status_reports_clickhouse_unreachable_on_a_non_200_reply(recorder_env, capsys):
    recorder_env.status["value"] = 503

    _ops.cmd_recorder_status(_recorder_args(recorder_env))

    out = capsys.readouterr().out
    assert "  Status:      unreachable (ck.example:8124)\n" in out
    assert "  Backlog:     0 files\n" in out


def test_recorder_status_flags_an_active_disk_guard_with_megabytes_free(recorder_env, monkeypatch, capsys):
    monkeypatch.setattr(os, "statvfs", lambda path: SimpleNamespace(f_frsize=1024, f_bavail=100 * 1024))

    _ops.cmd_recorder_status(_recorder_args(recorder_env))

    assert f"free=100 MB) {DASH} ACTIVE\n" in capsys.readouterr().out


def test_recorder_status_without_disk_information_reports_unknown(recorder_env, monkeypatch, capsys):
    def broken_statvfs(path):
        raise OSError("no statvfs")

    monkeypatch.setattr(os, "statvfs", broken_statvfs)

    _ops.cmd_recorder_status(_recorder_args(recorder_env))

    assert f"free=unknown) {DASH} unknown\n" in capsys.readouterr().out


def test_recorder_status_with_a_non_numeric_guard_threshold_reports_the_guard_unknown(
    recorder_env, monkeypatch, capsys
):
    monkeypatch.setenv("HFT_WAL_DISK_MIN_MB", "lots")

    _ops.cmd_recorder_status(_recorder_args(recorder_env))

    assert f"  Disk guard:  lots MB min (policy=drop, free=2.0 GB) {DASH} unknown\n" in capsys.readouterr().out


@pytest.mark.parametrize(("reason_arg", "expected_reason"), [(None, "operator_request"), ("bad fills", "bad fills")])
def test_quarantine_strategy_publishes_a_request_beside_the_state_file(
    tmp_path, monkeypatch, capsys, reason_arg, expected_reason
):
    monkeypatch.setattr(_ops, "uuid", SimpleNamespace(uuid4=lambda: SimpleNamespace(hex="req123")))
    args = Namespace(state_path=str(tmp_path / "rearm_state.json"), strategy_id="r47", reason=reason_arg)

    _ops.cmd_ops_quarantine_strategy(args)

    request_file = tmp_path / "quarantine_requests" / "req123.json"
    payload = json.loads(request_file.read_text())
    assert (payload["request_id"], payload["strategy_id"], payload["reason"]) == ("req123", "r47", expected_reason)
    out = capsys.readouterr().out
    assert out.startswith(f"Quarantine requested for r47 (request_id=req123, reason={expected_reason}). ")
    assert out.endswith("Reverse with: hft ops rearm-strategy --strategy-id r47\n")


def _request(status: FlattenStatus, **fields) -> FlattenRequest:
    return FlattenRequest(scope="all", scope_id=None, deadline_s=120, status=status, initiated_ns=1, **fields)


def test_flatten_via_gate_builds_its_own_gate_when_none_is_given(monkeypatch, capsys):
    submitted: list[dict] = []
    completed = _request(FlattenStatus.COMPLETED, fully_closed=2)

    class FakeGate:
        def submit(self, **kwargs):
            submitted.append(kwargs)

        def read_request(self):
            return completed

    monkeypatch.setattr(_ops, "FlattenGate", FakeGate)

    result = _ops._flatten_via_gate(scope="all", scope_id=None, deadline=45)

    assert result is completed
    assert submitted == [{"scope": "all", "scope_id": None, "deadline_s": 45}]
    assert capsys.readouterr().out == (
        "Flatten request submitted: scope=all id=None deadline=45s\nWaiting for running engine to process...\n"
    )


def test_flatten_strategy_scope_requires_a_scope_id(monkeypatch, capsys):
    def must_not_run(**kwargs):
        raise AssertionError("no request may be submitted without a scope id")

    monkeypatch.setattr(_ops, "_flatten_via_gate", must_not_run)

    with pytest.raises(SystemExit) as exc:
        _ops.cmd_ops_flatten(Namespace(scope="strategy", scope_id=None, deadline=60))

    assert exc.value.code == 2
    assert capsys.readouterr().err == "--scope strategy needs --scope-id\n"


def test_flatten_strategy_scope_warns_that_the_close_is_not_per_strategy(monkeypatch, capsys):
    seen: list[dict] = []

    def fake_via_gate(**kwargs):
        seen.append(kwargs)
        return _request(FlattenStatus.COMPLETED, fully_closed=1)

    monkeypatch.setattr(_ops, "_flatten_via_gate", fake_via_gate)

    _ops.cmd_ops_flatten(Namespace(scope="strategy", scope_id="r47", deadline=60))

    out = capsys.readouterr().out
    assert out.startswith("Note: closes every symbol r47 holds, for the platform's whole net position in it")
    assert "Flatten finished: fully_closed=1 partially_closed=0 failed=0" in out
    assert seen == [{"scope": "strategy", "scope_id": "r47", "deadline": 60, "poll_timeout_s": 90.0}]


def test_flatten_with_an_unfinished_status_prints_nothing_further_and_does_not_exit(monkeypatch, capsys):
    monkeypatch.setattr(_ops, "_flatten_via_gate", lambda **kwargs: _request(FlattenStatus.PENDING))

    assert _ops.cmd_ops_flatten(Namespace(scope="all", scope_id=None, deadline=60)) is None

    assert capsys.readouterr().out == ""
