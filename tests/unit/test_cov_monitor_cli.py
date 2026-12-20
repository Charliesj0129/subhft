"""Monitor CLI wrapper delegates to the async TUI entry point."""

from __future__ import annotations

import sys
import types

from hft_platform.monitor import cli


def _install_fake_tui(monkeypatch, return_value):
    calls: list[dict] = []

    async def fake_run_monitor(**kwargs):
        calls.append(kwargs)
        return return_value

    fake = types.ModuleType("hft_platform.monitor._tui")
    fake.run_monitor = fake_run_monitor
    monkeypatch.setitem(sys.modules, "hft_platform.monitor._tui", fake)
    return calls


def test_run_cli_forwards_arguments_and_returns_exit_code(monkeypatch):
    calls = _install_fake_tui(monkeypatch, 7)

    rc = cli.run_cli(watchlist_path="wl.yaml", symbols_path="sym.yaml", source="redis")

    assert rc == 7
    assert calls == [{"watchlist_path": "wl.yaml", "symbols_path": "sym.yaml", "source": "redis"}]


def test_run_cli_defaults_to_none_arguments(monkeypatch):
    calls = _install_fake_tui(monkeypatch, 0)

    rc = cli.run_cli()

    assert rc == 0
    assert calls == [{"watchlist_path": None, "symbols_path": None, "source": None}]
