"""Residual coverage for hft_platform.alpha.kill_ledger: unhappy sinks, corrupt ledgers, advisory log."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from structlog.testing import capture_logs

from hft_platform.alpha import audit, kill_ledger
from hft_platform.alpha.kill_ledger import (
    KillRecord,
    VerdictNotKillError,
    append_kill,
    latest_reason,
    read_kills,
)
from hft_platform.alpha.outcomes import Verdict, VerdictResult

NS = 1_700_000_000_000_000_000


def _record(**overrides: Any) -> KillRecord:
    base: dict[str, Any] = {
        "alpha_id": "alpha_x",
        "gate": "C",
        "reason": "gate_c_failed",
        "stable_artifact_hash": "hash_1",
        "scorecard_id": "sc_1",
        "killed_at": NS,
    }
    base.update(overrides)
    return KillRecord(**base)


@pytest.fixture(autouse=True)
def _isolated_ledger(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    path = tmp_path / "_kill_ledger.jsonl"
    monkeypatch.setenv("HFT_ALPHA_KILL_LEDGER_PATH", str(path))
    monkeypatch.delenv("HFT_KILL_LIFECYCLE_ADVISORY_LOG", raising=False)
    monkeypatch.setattr(audit, "_is_enabled", lambda: False)
    kill_ledger._reset_cache_for_tests()
    return path


class _Result:
    def __init__(self, rows: list[list[Any]]) -> None:
        self.result_rows = rows


class _ScriptedClient:
    def __init__(self, *, query_error: Exception | None = None, insert_error: Exception | None = None) -> None:
        self.query_error = query_error
        self.insert_error = insert_error
        self.inserts: list[tuple[str, list[list[Any]], list[str]]] = []

    def query(self, sql: str, parameters: dict[str, Any]) -> _Result:
        if self.query_error is not None:
            raise self.query_error
        return _Result([[0]])

    def insert(self, table: str, rows: list[list[Any]], column_names: list[str]) -> None:
        if self.insert_error is not None:
            raise self.insert_error
        self.inserts.append((table, rows, column_names))


def test_from_verdict_kill_without_any_reason_is_refused() -> None:
    nameless_kill = VerdictResult(verdict=Verdict.KILL, reasons=())

    with pytest.raises(VerdictNotKillError, match="KILL verdict names no gate"):
        KillRecord.from_verdict(alpha_id="alpha_x", gate="C", verdict=nameless_kill, run_id="run-1")


def test_from_verdict_accepts_stored_dict_form_and_joins_reasons() -> None:
    stored = {"verdict": "KILL", "reasons": ["edge_per_round_trip", "trade_concentration"]}

    record = KillRecord.from_verdict(alpha_id="alpha_x", gate="C", verdict=stored, run_id="run-9")

    assert record.reason == "edge_per_round_trip|trade_concentration"
    assert record.run_id == "run-9"
    assert record.kill_id() != _record(run_id="").kill_id()


def test_cache_warm_keeps_only_well_formed_rows(tmp_path: Path) -> None:
    ledger = tmp_path / "warm.jsonl"
    ledger.write_text(
        "\n".join(
            [
                json.dumps({"alpha_id": "a1", "kill_id": "k1"}),
                "",
                "   ",
                "{not json",
                json.dumps([1, 2, 3]),
                json.dumps(7),
                json.dumps({"alpha_id": "", "kill_id": "k2"}),
                json.dumps({"alpha_id": "a3"}),
                json.dumps({"kill_id": "k4"}),
                json.dumps({"alpha_id": "a5", "kill_id": "k5"}),
            ]
        )
        + "\n"
    )
    cache = kill_ledger._JsonlCache()

    cache.warm(ledger)

    assert cache.seen == {("a1", "k1"), ("a5", "k5")}
    assert cache.contains("a1", "k1") is True
    assert cache.contains("a1", "k5") is False
    assert cache.warmed_for == ledger


def test_cache_warm_logs_and_stays_empty_when_ledger_is_unreadable(tmp_path: Path) -> None:
    unreadable = tmp_path / "ledger_is_a_directory"
    unreadable.mkdir()
    cache = kill_ledger._JsonlCache()

    with capture_logs() as logs:
        cache.warm(unreadable)

    assert cache.seen == set()
    warm_failures = [e for e in logs if e["event"] == "kill_ledger jsonl warm failed"]
    assert len(warm_failures) == 1
    assert warm_failures[0]["path"] == str(unreadable)
    assert warm_failures[0]["log_level"] == "warning"


def test_cache_warm_is_skipped_for_same_path_once_populated(tmp_path: Path) -> None:
    ledger = tmp_path / "warm.jsonl"
    ledger.write_text(json.dumps({"alpha_id": "a1", "kill_id": "k1"}) + "\n")
    cache = kill_ledger._JsonlCache()
    cache.warm(ledger)
    ledger.write_text(json.dumps({"alpha_id": "a2", "kill_id": "k2"}) + "\n")

    cache.warm(ledger)

    assert cache.seen == {("a1", "k1")}


def test_lifecycle_advisory_logged_only_when_opted_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_KILL_LIFECYCLE_ADVISORY_LOG", "1")

    with capture_logs() as logs:
        assert append_kill(_record()) is True

    advisories = [e for e in logs if e["event"] == "alpha_kill_recorded"]
    assert len(advisories) == 1
    assert advisories[0]["alpha_id"] == "alpha_x"
    assert advisories[0]["gate"] == "C"
    assert advisories[0]["reason"] == "gate_c_failed"
    assert "research/archive/" in advisories[0]["next_steps"]
    assert "status: KILLED" in advisories[0]["next_steps"]


def test_lifecycle_advisory_silent_by_default_and_for_duplicates(monkeypatch: pytest.MonkeyPatch) -> None:
    with capture_logs() as quiet:
        assert append_kill(_record()) is True
    assert [e for e in quiet if e["event"] == "alpha_kill_recorded"] == []

    monkeypatch.setenv("HFT_KILL_LIFECYCLE_ADVISORY_LOG", "1")
    with capture_logs() as dup:
        assert append_kill(_record()) is False
    assert [e for e in dup if e["event"] == "alpha_kill_recorded"] == []


def test_ch_precheck_failure_falls_back_to_jsonl(monkeypatch: pytest.MonkeyPatch, _isolated_ledger: Path) -> None:
    client = _ScriptedClient(query_error=RuntimeError("ch down"))
    monkeypatch.setattr(audit, "_is_enabled", lambda: True)
    monkeypatch.setattr(audit, "_get_client", lambda: client)

    with capture_logs() as logs:
        assert append_kill(_record()) is True

    assert client.inserts == []
    assert any(e["event"] == "kill_ledger CH dedupe pre-check failed" and e["alpha_id"] == "alpha_x" for e in logs)
    rows = [json.loads(line) for line in _isolated_ledger.read_text().splitlines()]
    assert [r["alpha_id"] for r in rows] == ["alpha_x"]


def test_ch_insert_failure_falls_back_to_jsonl(monkeypatch: pytest.MonkeyPatch, _isolated_ledger: Path) -> None:
    client = _ScriptedClient(insert_error=RuntimeError("insert rejected"))
    monkeypatch.setattr(audit, "_is_enabled", lambda: True)
    monkeypatch.setattr(audit, "_get_client", lambda: client)

    with capture_logs() as logs:
        assert append_kill(_record()) is True

    assert any(e["event"] == "kill_ledger CH insert failed" and e["alpha_id"] == "alpha_x" for e in logs)
    assert len(_isolated_ledger.read_text().splitlines()) == 1


def test_ch_success_skips_jsonl_sink(monkeypatch: pytest.MonkeyPatch, _isolated_ledger: Path) -> None:
    client = _ScriptedClient()
    monkeypatch.setattr(audit, "_is_enabled", lambda: True)
    monkeypatch.setattr(audit, "_get_client", lambda: client)

    assert append_kill(_record()) is True

    table, rows, columns = client.inserts[0]
    assert table == "audit.alpha_kill_ledger"
    assert dict(zip(columns, rows[0], strict=True))["killed_at"] == NS
    assert not _isolated_ledger.exists()


def test_jsonl_append_failure_reports_false_and_does_not_remember(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("a regular file where a directory is needed")
    target = blocker / "ledger.jsonl"
    monkeypatch.setenv("HFT_ALPHA_KILL_LEDGER_PATH", str(target))
    kill_ledger._reset_cache_for_tests()

    with capture_logs() as logs:
        assert append_kill(_record()) is False

    failures = [e for e in logs if e["event"] == "kill_ledger jsonl append failed"]
    assert len(failures) == 1
    assert failures[0]["path"] == str(target)
    assert kill_ledger._CACHE.contains("alpha_x", _record().kill_id()) is False


def test_read_kills_skips_blank_corrupt_and_incomplete_rows(_isolated_ledger: Path) -> None:
    good = {"alpha_id": "a1", "gate": "A", "reason": "r1", "killed_at": 5}
    _isolated_ledger.write_text(
        "\n".join(
            [
                json.dumps(good),
                "",
                "{broken",
                json.dumps({"alpha_id": "a2", "gate": "A"}),
                json.dumps({"alpha_id": "a3", "gate": "Z", "reason": "bad gate"}),
                json.dumps({"alpha_id": "a4", "gate": "A", "reason": "r4", "killed_at": "soon"}),
                json.dumps({"alpha_id": "a5", "gate": "A", "reason": "r5", "killed_at": None}),
                json.dumps([1, 2]),
                json.dumps({"alpha_id": "a6", "gate": "B", "reason": "r6", "killed_by": "me", "run_id": "run-6"}),
            ]
        )
        + "\n"
    )

    kills = read_kills()

    assert [k.alpha_id for k in kills] == ["a1", "a6"]
    assert kills[0].killed_at == 5
    assert kills[1].killed_by == "me"
    assert kills[1].run_id == "run-6"
    assert kills[1].killed_at == 0


def test_latest_reason_ignores_corrupt_trailing_line(_isolated_ledger: Path) -> None:
    _isolated_ledger.write_text(
        json.dumps({"alpha_id": "a1", "gate": "A", "reason": "first"})
        + "\n"
        + json.dumps({"alpha_id": "a1", "gate": "B", "reason": "second"})
        + "\n{truncated"
    )

    assert latest_reason("a1") == "second"
    assert latest_reason("other") is None


@pytest.mark.xfail(
    strict=True,
    raises=AttributeError,
    reason="read_kills(alpha_id=...) raises AttributeError on a valid-JSON non-object line; _JsonlCache.warm skips it",
)
def test_read_kills_filtered_by_alpha_skips_non_object_json_line(_isolated_ledger: Path) -> None:
    _isolated_ledger.write_text(
        json.dumps([1, 2]) + "\n" + json.dumps({"alpha_id": "a1", "gate": "A", "reason": "r"}) + "\n"
    )

    assert [k.alpha_id for k in read_kills(alpha_id="a1")] == ["a1"]
