"""Coverage tests for hft_platform.cli._parser: the monitor subcommand handler."""

from __future__ import annotations

import sys
import types

import pytest

from hft_platform.cli import _parser


@pytest.fixture()
def run_cli_calls(monkeypatch):
    calls: list[dict] = []
    return_codes = {"value": 0}

    def fake_run_cli(*, watchlist_path=None, symbols_path=None, source=None):
        calls.append({"watchlist_path": watchlist_path, "symbols_path": symbols_path, "source": source})
        return return_codes["value"]

    module = types.ModuleType("hft_platform.monitor.cli")
    module.run_cli = fake_run_cli
    monkeypatch.setitem(sys.modules, "hft_platform.monitor.cli", module)
    monkeypatch.setenv("HFT_MONITOR_DATA_SOURCE", "preset")
    return types.SimpleNamespace(calls=calls, return_codes=return_codes)


def test_monitor_subcommand_is_wired_to_the_handler():
    args = _parser.build_parser().parse_args(["monitor", "--data-source", "shm"])

    assert args.func is _parser._cmd_monitor
    assert args.data_source == "shm"


def test_monitor_data_source_flag_sets_the_environment_and_exit_code_propagates(run_cli_calls):
    run_cli_calls.return_codes["value"] = 3
    args = _parser.build_parser().parse_args(
        ["monitor", "--watchlist", "w.yaml", "--symbols", "s.yaml", "--data-source", "ch"]
    )

    with pytest.raises(SystemExit) as exc:
        args.func(args)

    assert exc.value.code == 3
    assert run_cli_calls.calls == [{"watchlist_path": "w.yaml", "symbols_path": "s.yaml", "source": None}]
    import os

    assert os.environ["HFT_MONITOR_DATA_SOURCE"] == "ch"


def test_monitor_without_data_source_leaves_the_environment_alone(run_cli_calls):
    args = _parser.build_parser().parse_args(["monitor"])

    with pytest.raises(SystemExit) as exc:
        args.func(args)

    assert exc.value.code == 0
    assert run_cli_calls.calls == [{"watchlist_path": None, "symbols_path": None, "source": None}]
    import os

    assert os.environ["HFT_MONITOR_DATA_SOURCE"] == "preset"
