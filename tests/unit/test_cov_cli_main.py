"""Coverage tests for hft_platform.cli.__main__: python -m hft_platform.cli delegates to main()."""

from __future__ import annotations

import runpy

import pytest


@pytest.mark.parametrize("return_code", [0, 7])
def test_running_the_package_exits_with_the_return_code_of_main(monkeypatch, return_code):
    calls: list[bool] = []

    def fake_main() -> int:
        calls.append(True)
        return return_code

    monkeypatch.setattr("hft_platform.cli.main", fake_main)

    with pytest.raises(SystemExit) as exc:
        runpy.run_module("hft_platform.cli", run_name="__main__")

    assert exc.value.code == return_code
    assert calls == [True]
