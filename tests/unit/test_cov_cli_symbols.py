"""Coverage tests for hft_platform.cli._symbols: build, preview, validate and sync commands."""

from __future__ import annotations

import sys
import types
from argparse import Namespace
from types import SimpleNamespace

import pytest
import yaml

from hft_platform.cli import _symbols


class _FakeContractCacheRegressionError(Exception):
    pass


class _FakeContractIndex:
    def __init__(self, contracts, metrics_by_code) -> None:
        self.contracts = contracts
        self.metrics_by_code = metrics_by_code
        self.require_underlying = False


class _SymbolsHarness:
    """A stand-in for hft_platform.config.symbols that records every call."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.build_result = SimpleNamespace(symbols=[{"code": "2330"}, {"code": "2317"}], errors=[], warnings=[])
        self.validation = SimpleNamespace(errors=[], warnings=[])
        self.cache_index = SimpleNamespace(require_underlying=False)
        self.broker_contracts = [{"code": "TMFA6"}]
        self.metrics = {"TMFA6": {"adv": 1}}
        self.regression_error: Exception | None = None

    def module(self) -> types.ModuleType:
        mod = types.ModuleType("hft_platform.config.symbols")
        mod.ContractIndex = _FakeContractIndex
        mod.ContractCacheRegressionError = _FakeContractCacheRegressionError
        mod.build_symbols = self._build_symbols
        mod.load_contract_cache = self._load_contract_cache
        mod.load_metrics_cache = self._load_metrics_cache
        mod.fetch_contracts_from_broker = self._fetch_contracts
        mod.preview_lines = self._preview_lines
        mod.validate_symbols = self._validate_symbols
        mod.write_symbols_yaml = self._write_symbols_yaml
        mod.write_contract_cache = self._write_contract_cache
        return mod

    def _build_symbols(self, list_path, contract_index):
        self.calls.append(("build_symbols", list_path, contract_index))
        return self.build_result

    def _load_contract_cache(self, contracts_path, metrics_path):
        self.calls.append(("load_contract_cache", contracts_path, metrics_path))
        return self.cache_index

    def _load_metrics_cache(self, metrics_path):
        self.calls.append(("load_metrics_cache", metrics_path))
        return self.metrics

    def _fetch_contracts(self):
        self.calls.append(("fetch_contracts_from_broker",))
        return self.broker_contracts

    def _preview_lines(self, result, sample, validation):
        self.calls.append(("preview_lines", result, sample, validation))
        return ["preview line 1", f"sample={sample}"]

    def _validate_symbols(self, symbols, contract_index, max_subscriptions):
        self.calls.append(("validate_symbols", symbols, contract_index, max_subscriptions))
        return self.validation

    def _write_symbols_yaml(self, symbols, output):
        self.calls.append(("write_symbols_yaml", symbols, output))

    def _write_contract_cache(self, contracts, path, allow_regression):
        self.calls.append(("write_contract_cache", contracts, path, allow_regression))
        if self.regression_error is not None:
            raise self.regression_error

    def names(self) -> list[str]:
        return [call[0] for call in self.calls]

    def call(self, name: str) -> tuple:
        (found,) = [call for call in self.calls if call[0] == name]
        return found


@pytest.fixture()
def harness(monkeypatch):
    fake = _SymbolsHarness()
    monkeypatch.setitem(sys.modules, "hft_platform.config.symbols", fake.module())
    return fake


def _args(**overrides) -> Namespace:
    values = {
        "no_contracts": False,
        "contracts": "contracts.json",
        "metrics": "metrics.json",
        "list_path": "symbols.list",
        "output": "symbols.yaml",
        "preview": False,
        "sample": 5,
        "online": False,
        "symbols_path": None,
    }
    values.update(overrides)
    return Namespace(**values)


def test_resolve_symbols_with_shioaji_broker_prints_the_resolved_exchanges(monkeypatch, capsys):
    monkeypatch.setenv("HFT_BROKER", "shioaji")
    monkeypatch.setattr(
        "hft_platform.feed_adapter.contract_fetcher.resolve_symbol_exchanges",
        lambda symbols: [{"code": "2330", "exchange": "TSE"}],
    )

    _symbols.cmd_resolve_symbols(Namespace(symbols=["2330"], output=None))

    assert yaml.safe_load(capsys.readouterr().out) == {"symbols": [{"code": "2330", "exchange": "TSE"}]}


def test_resolve_symbols_shioaji_is_its_own_function_not_an_alias_of_the_command():
    assert _symbols._resolve_symbols_shioaji is not _symbols.cmd_resolve_symbols


def test_resolve_symbols_shioaji_without_symbols_exits_with_a_message(capsys):
    with pytest.raises(SystemExit) as exit_info:
        _symbols._resolve_symbols_shioaji(Namespace(symbols=[], output=None))

    assert exit_info.value.code == 1
    assert capsys.readouterr().out == "No symbols provided via args, please provide list.\n"


def test_resolve_symbols_shioaji_reports_a_resolver_runtime_error_and_exits(monkeypatch, capsys):
    def failing_resolver(symbols):
        raise RuntimeError("login refused")

    monkeypatch.setattr("hft_platform.feed_adapter.contract_fetcher.resolve_symbol_exchanges", failing_resolver)

    with pytest.raises(SystemExit) as exit_info:
        _symbols._resolve_symbols_shioaji(Namespace(symbols=["2330"], output=None))

    assert exit_info.value.code == 1
    assert capsys.readouterr().out == "Error: login refused\n"


def test_resolve_symbols_shioaji_warns_for_each_code_the_resolver_did_not_return(monkeypatch, capsys):
    monkeypatch.setattr(
        "hft_platform.feed_adapter.contract_fetcher.resolve_symbol_exchanges",
        lambda symbols: [{"code": "2330", "exchange": "TSE"}],
    )

    _symbols._resolve_symbols_shioaji(Namespace(symbols=["2330", "9999", "8888"], output=None))

    out = capsys.readouterr().out
    assert "Warning: 9999 not found in TSE/OTC contracts." in out
    assert "Warning: 8888 not found in TSE/OTC contracts." in out
    assert "Warning: 2330" not in out
    assert yaml.safe_load(out.split("contracts.\n")[-1]) == {"symbols": [{"code": "2330", "exchange": "TSE"}]}


def test_resolve_symbols_shioaji_writes_the_yaml_to_the_output_path(monkeypatch, capsys, tmp_path):
    rows = [{"code": "2330", "exchange": "TSE"}, {"code": "6488", "exchange": "OTC"}]
    monkeypatch.setattr("hft_platform.feed_adapter.contract_fetcher.resolve_symbol_exchanges", lambda symbols: rows)
    target = tmp_path / "resolved.yaml"

    _symbols._resolve_symbols_shioaji(Namespace(symbols=["2330", "6488"], output=str(target)))

    assert yaml.safe_load(target.read_text()) == {"symbols": rows}
    assert capsys.readouterr().out == f"Written to {target}\n"


def test_build_marks_the_cache_index_underlying_required_and_writes_the_yaml(harness, capsys):
    _symbols.cmd_symbols_build(_args())

    assert harness.cache_index.require_underlying is True
    assert harness.names() == ["load_contract_cache", "build_symbols", "validate_symbols", "write_symbols_yaml"]
    assert harness.call("load_contract_cache") == ("load_contract_cache", "contracts.json", "metrics.json")
    assert harness.call("build_symbols") == ("build_symbols", "symbols.list", harness.cache_index)
    assert harness.call("validate_symbols") == (
        "validate_symbols",
        harness.build_result.symbols,
        harness.cache_index,
        480,
    )
    assert harness.call("write_symbols_yaml") == ("write_symbols_yaml", harness.build_result.symbols, "symbols.yaml")
    assert capsys.readouterr().out == "Written 2 symbols to symbols.yaml\n"


def test_build_without_contracts_passes_no_index(harness, capsys):
    _symbols.cmd_symbols_build(_args(no_contracts=True, loop_id="r47_tmf_v1"))

    assert "load_contract_cache" not in harness.names()
    assert harness.call("build_symbols") == ("build_symbols", "symbols.list", None)
    assert harness.call("validate_symbols")[3] == 8
    assert harness.cache_index.require_underlying is False


def test_build_with_preview_prints_the_preview_lines_before_writing(harness, capsys):
    _symbols.cmd_symbols_build(_args(preview=True, sample=3))

    assert capsys.readouterr().out == "preview line 1\nsample=3\nWritten 2 symbols to symbols.yaml\n"
    _, result, sample, validation = harness.call("preview_lines")
    assert (result, sample, validation) == (harness.build_result, 3, harness.validation)


def test_preview_prints_lines_and_never_writes(harness, capsys):
    _symbols.cmd_symbols_preview(_args(sample=2, max_subscriptions=11))

    assert capsys.readouterr().out == "preview line 1\nsample=2\n"
    assert harness.cache_index.require_underlying is True
    assert harness.call("validate_symbols")[3] == 11
    assert "write_symbols_yaml" not in harness.names()


def test_preview_without_contracts_skips_the_cache(harness, capsys):
    _symbols.cmd_symbols_preview(_args(no_contracts=True))

    assert "load_contract_cache" not in harness.names()
    assert harness.call("build_symbols")[2] is None
    assert harness.cache_index.require_underlying is False


def test_preview_prints_warnings_after_the_preview_and_succeeds(harness, capsys):
    harness.build_result.warnings = ["build warning"]
    harness.validation.warnings = ["validation warning"]

    _symbols.cmd_symbols_preview(_args())

    assert capsys.readouterr().out == ("preview line 1\nsample=5\nWarnings:\n- build warning\n- validation warning\n")


def test_preview_exits_one_when_there_are_errors(harness, capsys):
    harness.build_result.errors = ["bad list"]
    harness.validation.errors = ["too many"]

    with pytest.raises(SystemExit) as exc:
        _symbols.cmd_symbols_preview(_args())

    assert exc.value.code == 1
    assert capsys.readouterr().out.endswith("Errors:\n- bad list\n- too many\n")


def test_validate_online_builds_the_index_from_broker_contracts_and_metrics(harness, capsys):
    _symbols.cmd_symbols_validate(_args(online=True))

    assert harness.call("load_metrics_cache") == ("load_metrics_cache", "metrics.json")
    assert "load_contract_cache" not in harness.names()
    index = harness.call("build_symbols")[2]
    assert isinstance(index, _FakeContractIndex)
    assert index.contracts == harness.broker_contracts
    assert index.metrics_by_code == harness.metrics
    assert capsys.readouterr().out == "Configuration is valid.\n"


def test_validate_online_without_a_metrics_path_uses_empty_metrics(harness):
    _symbols.cmd_symbols_validate(_args(online=True, metrics=None))

    assert "load_metrics_cache" not in harness.names()
    assert harness.call("build_symbols")[2].metrics_by_code == {}


def test_validate_offline_loads_the_contract_cache(harness, capsys):
    _symbols.cmd_symbols_validate(_args())

    assert harness.call("load_contract_cache") == ("load_contract_cache", "contracts.json", "metrics.json")
    assert harness.call("build_symbols")[2] is harness.cache_index
    assert capsys.readouterr().out == "Configuration is valid.\n"


def test_validate_with_no_contracts_uses_no_index(harness):
    _symbols.cmd_symbols_validate(_args(no_contracts=True))

    assert harness.names() == ["build_symbols", "validate_symbols"]
    assert harness.call("build_symbols")[2] is None


def test_validate_reads_symbols_from_a_yaml_file_instead_of_building(harness, tmp_path, capsys):
    path = tmp_path / "symbols.yaml"
    path.write_text(yaml.safe_dump({"symbols": [{"code": "2330"}]}))

    _symbols.cmd_symbols_validate(_args(symbols_path=str(path), no_contracts=True, max_subscriptions=7))

    assert harness.names() == ["validate_symbols"]
    assert harness.call("validate_symbols") == ("validate_symbols", [{"code": "2330"}], None, 7)
    assert capsys.readouterr().out == "Configuration is valid.\n"


def test_validate_treats_an_empty_yaml_file_as_no_symbols(harness, tmp_path):
    path = tmp_path / "empty.yaml"
    path.write_text("")

    _symbols.cmd_symbols_validate(_args(symbols_path=str(path), no_contracts=True))

    assert harness.call("validate_symbols")[1] == []


def test_validate_exits_before_validating_when_building_the_list_fails(harness, capsys):
    harness.build_result.errors = ["unparsable list"]
    harness.build_result.warnings = ["odd line"]

    with pytest.raises(SystemExit) as exc:
        _symbols.cmd_symbols_validate(_args(no_contracts=True))

    assert exc.value.code == 1
    assert "validate_symbols" not in harness.names()
    assert capsys.readouterr().out == "Warnings:\n- odd line\nErrors:\n- unparsable list\n"


def test_validate_exits_one_on_validation_errors(harness, capsys):
    harness.validation.errors = ["unknown symbol"]

    with pytest.raises(SystemExit) as exc:
        _symbols.cmd_symbols_validate(_args(no_contracts=True))

    assert exc.value.code == 1
    assert capsys.readouterr().out == "Errors:\n- unknown symbol\n"


def test_validate_warnings_alone_still_report_the_configuration_valid(harness, capsys):
    harness.validation.warnings = ["near the limit"]

    _symbols.cmd_symbols_validate(_args(no_contracts=True))

    assert capsys.readouterr().out == "Warnings:\n- near the limit\nConfiguration is valid.\n"


def test_sync_writes_the_cache_then_the_symbols_yaml(harness, capsys):
    _symbols.cmd_symbols_sync(_args(preview=True, sample=4, allow_contract_regression=True))

    assert harness.names() == [
        "fetch_contracts_from_broker",
        "write_contract_cache",
        "load_metrics_cache",
        "build_symbols",
        "validate_symbols",
        "preview_lines",
        "write_symbols_yaml",
    ]
    assert harness.call("write_contract_cache") == (
        "write_contract_cache",
        harness.broker_contracts,
        "contracts.json",
        True,
    )
    index = harness.call("build_symbols")[2]
    assert isinstance(index, _FakeContractIndex)
    assert (index.contracts, index.metrics_by_code) == (harness.broker_contracts, harness.metrics)
    assert harness.call("validate_symbols")[3] == 480
    assert capsys.readouterr().out == (
        "preview line 1\nsample=4\nWritten 2 symbols to symbols.yaml\nContract cache saved to contracts.json\n"
    )


def test_sync_defaults_to_refusing_a_shrunken_contract_listing(harness):
    _symbols.cmd_symbols_sync(_args(metrics=None))

    assert harness.call("write_contract_cache")[3] is False
    assert "load_metrics_cache" not in harness.names()
    assert harness.call("build_symbols")[2].metrics_by_code == {}


def test_sync_stops_without_writing_symbols_when_the_cache_would_regress(harness, capsys):
    harness.regression_error = _FakeContractCacheRegressionError("listing shrank from 100 to 3")

    with pytest.raises(SystemExit) as exc:
        _symbols.cmd_symbols_sync(_args())

    assert exc.value.code == 1
    assert harness.names() == ["fetch_contracts_from_broker", "write_contract_cache"]
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "Contract cache NOT written (contracts.json kept): listing shrank from 100 to 3\n"
        "Re-run with --allow-contract-regression if the broker listing really shrank.\n"
    )


def test_sync_prints_warnings_and_still_writes(harness, capsys):
    harness.validation.warnings = ["near the limit"]

    _symbols.cmd_symbols_sync(_args())

    out = capsys.readouterr().out
    assert out.startswith("Warnings:\n- near the limit\n")
    assert "write_symbols_yaml" in harness.names()


def test_sync_exits_one_on_errors_and_does_not_write_symbols(harness, capsys):
    harness.build_result.errors = ["bad list"]

    with pytest.raises(SystemExit) as exc:
        _symbols.cmd_symbols_sync(_args())

    assert exc.value.code == 1
    assert "write_symbols_yaml" not in harness.names()
    assert capsys.readouterr().out == "Errors:\n- bad list\n"
