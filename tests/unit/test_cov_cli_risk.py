"""Coverage tests for hft_platform.cli._risk: manual latch listing and rearm."""

from __future__ import annotations

import json
from argparse import Namespace

import pytest

from hft_platform.cli import _risk
from hft_platform.risk import manual_latches


@pytest.fixture()
def latch_dir(tmp_path, monkeypatch):
    directory = tmp_path / "latches"
    monkeypatch.setenv(manual_latches.DIR_ENV, str(directory))
    monkeypatch.setattr(_risk.getpass, "getuser", lambda: "tester")
    return directory


def test_latches_command_reports_none_when_nothing_is_latched(latch_dir, capsys):
    _risk.cmd_risk_latches(Namespace())

    assert capsys.readouterr().out == "Manual latches: none\nHalt causes: none\n"


def test_latches_command_lists_each_latch_with_reason_and_token(latch_dir, capsys):
    manual_latches.activate(manual_latches.RECONCILIATION_MISMATCH, "books differ", actor="engine")
    manual_latches.activate(manual_latches.DAILY_LOSS, "lost too much", actor="engine")
    tokens = manual_latches.tokens()

    _risk.cmd_risk_latches(Namespace())

    assert capsys.readouterr().out == (
        f"Manual latches ({latch_dir}):\n"
        f"  daily_loss: lost too much  token={tokens['daily_loss']}\n"
        f"  reconciliation_mismatch: books differ  token={tokens['reconciliation_mismatch']}\n"
        "Halt causes: none\n"
    )


def test_status_command_prints_latches_after_the_kill_switch_state(latch_dir, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HFT_KILL_SWITCH_PATH", str(tmp_path / "absent_kill_switch"))
    manual_latches.activate(manual_latches.DAILY_LOSS, "lost too much", actor="engine")

    _risk.cmd_risk_status(Namespace())

    out = capsys.readouterr().out
    assert out.startswith("Status: INACTIVE\n")
    assert "  daily_loss: lost too much  token=" in out


def test_rearm_with_the_listed_token_releases_the_latch_and_audits_the_actor(latch_dir, capsys):
    manual_latches.activate(manual_latches.DAILY_LOSS, "lost too much", actor="engine")
    token = manual_latches.tokens()["daily_loss"]

    _risk.cmd_risk_rearm(Namespace(latch="daily_loss", token=token, reason="reviewed the book"))

    assert manual_latches.active() == {}
    audit = latch_dir / manual_latches.AUDIT_FILE
    entry = json.loads(audit.read_text().splitlines()[0])
    assert entry["actor"] == "cli:tester"
    assert entry["reason"] == "reviewed the book"
    out = capsys.readouterr().out
    assert out == (
        f"Manual latch daily_loss RELEASED (audit: {audit})\n"
        "The engine applies it on its next supervise tick; no restart is needed.\n"
    )


def test_rearm_with_a_wrong_token_is_refused_and_keeps_the_latch(latch_dir, capsys):
    manual_latches.activate(manual_latches.DAILY_LOSS, "lost too much", actor="engine")

    with pytest.raises(SystemExit) as exc:
        _risk.cmd_risk_rearm(Namespace(latch="daily_loss", token="not-the-token", reason="trying"))

    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert captured.err.startswith("Refused: ")
    assert captured.out == ""
    assert list(manual_latches.active()) == ["daily_loss"]


def test_rearm_of_an_unknown_latch_name_is_refused(latch_dir, capsys):
    with pytest.raises(SystemExit) as exc:
        _risk.cmd_risk_rearm(Namespace(latch="no_such_latch", token="x", reason="why"))

    assert exc.value.code == 1
    assert "No latch or halt cause no_such_latch found" in capsys.readouterr().err


def test_rearm_of_an_absent_latch_says_so_and_changes_nothing(latch_dir, capsys):
    _risk.cmd_risk_rearm(Namespace(latch="daily_loss", token="x", reason="why"))

    assert capsys.readouterr().out == f"No manual latch daily_loss found in {latch_dir}\n"
    assert not (latch_dir / manual_latches.AUDIT_FILE).exists()
