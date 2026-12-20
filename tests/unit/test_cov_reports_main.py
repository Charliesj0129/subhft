"""Coverage tests for the python -m hft_platform.reports entry point."""

from __future__ import annotations

import runpy

import pytest


def test_module_execution_delegates_to_pipeline_main(monkeypatch: pytest.MonkeyPatch) -> None:
    """Running the package as a script calls pipeline.main exactly once."""
    calls: list[str] = []
    monkeypatch.setattr("hft_platform.reports.pipeline.main", lambda: calls.append("main"))

    runpy.run_module("hft_platform.reports", run_name="__main__")

    assert calls == ["main"]


def test_module_execution_propagates_exit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    """A SystemExit from pipeline.main escapes the module run unchanged."""

    def _exit() -> None:
        raise SystemExit(3)

    monkeypatch.setattr("hft_platform.reports.pipeline.main", _exit)

    with pytest.raises(SystemExit) as excinfo:
        runpy.run_module("hft_platform.reports", run_name="__main__")

    assert excinfo.value.code == 3
