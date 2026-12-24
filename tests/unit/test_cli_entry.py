"""Commands run through the real parser, so a rebound name or a reordered export cannot hide behind a mock."""

import pytest

from hft_platform.cli import _symbols
from tests.cli_entry import ordered_rows, run_cli

FETCHER = "hft_platform.feed_adapter.contract_fetcher.resolve_symbol_exchanges"
ROWS = [{"exchange": "OTC", "code": "6488"}, {"exchange": "TSE", "code": "0050"}]


@pytest.fixture
def asked(monkeypatch):
    seen: list[list[str]] = []

    def fetch(symbols):
        seen.append(list(symbols))
        return [row.copy() for row in ROWS]

    monkeypatch.delenv("HFT_BROKER", raising=False)
    monkeypatch.setattr(FETCHER, fetch)
    return seen


def test_config_resolve_reaches_the_fetcher_and_keeps_every_order(asked, tmp_path, capsys):
    out = tmp_path / "symbols.yaml"
    run_cli(["config", "resolve", "6488", "9999", "0050", "--output", str(out)])
    assert asked == [["6488", "9999", "0050"]]
    assert ordered_rows(out.read_text(), "symbols") == [list(row.items()) for row in ROWS]
    warned = [line for line in capsys.readouterr().out.splitlines() if line.startswith("Warning")]
    assert len(warned) == 1 and "9999" in warned[0]


def test_rebinding_the_helper_to_its_caller_breaks_dispatch(asked, monkeypatch):
    monkeypatch.setattr(_symbols, "_resolve_symbols_shioaji", _symbols.cmd_resolve_symbols)
    with pytest.raises(RecursionError):
        run_cli(["config", "resolve", "6488", "0050"])


def test_ordered_rows_sees_what_dictionary_equality_does_not():
    as_written, columns_sorted = "s:\n- {b: 1, a: 2}\n", "s:\n- {a: 2, b: 1}\n"
    assert ordered_rows(as_written, "s") != ordered_rows(columns_sorted, "s")
