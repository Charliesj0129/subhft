"""Coverage tests for hft_platform.cli._golive: the text report of the go-live checklist."""

from __future__ import annotations

from argparse import Namespace

import pytest

from hft_platform.cli import _golive


def _check(name: str, ok: bool, detail: str):
    return lambda: {"name": name, "ok": ok, "detail": detail}


def _run(monkeypatch, capsys, checks, args):
    monkeypatch.setattr(_golive, "_ALL_CHECKS", checks)
    with pytest.raises(SystemExit) as exc:
        _golive.cmd_golive_check(args)
    return exc.value.code, capsys.readouterr().out


def test_text_report_lists_every_check_and_exits_zero_when_all_pass(monkeypatch, capsys):
    checks = {"alpha": _check("alpha", True, "fine"), "beta": _check("beta", True, "also fine")}

    code, out = _run(monkeypatch, capsys, checks, Namespace(skip=[], json=False))

    assert code == 0
    assert out == "  [PASS] alpha: fine\n  [PASS] beta: also fine\n\nGo-live: READY\n"


def test_text_report_marks_a_failing_check_and_exits_one(monkeypatch, capsys):
    checks = {"alpha": _check("alpha", True, "fine"), "beta": _check("beta", False, "broken")}

    code, out = _run(monkeypatch, capsys, checks, Namespace(skip=[], json=False))

    assert code == 1
    assert out == "  [PASS] alpha: fine\n  [FAIL] beta: broken\n\nGo-live: NOT READY\n"


def test_text_report_shows_a_skipped_check_as_passing_without_running_it(monkeypatch, capsys):
    def must_not_run():
        raise AssertionError("a skipped check must not run")

    checks = {"alpha": _check("alpha", True, "fine"), "beta": must_not_run}

    code, out = _run(monkeypatch, capsys, checks, Namespace(skip=["beta"], json=False))

    assert code == 0
    assert "  [PASS] beta: SKIPPED" in out
    assert out.endswith("Go-live: READY\n")


def test_missing_flags_default_to_text_output_with_nothing_skipped(monkeypatch, capsys):
    checks = {"alpha": _check("alpha", True, "fine")}

    code, out = _run(monkeypatch, capsys, checks, Namespace())

    assert code == 0
    assert out == "  [PASS] alpha: fine\n\nGo-live: READY\n"
