"""Edge cases of watchlist loading, auto-derive merging and contract helpers."""

from __future__ import annotations

from pathlib import Path

import pytest

from hft_platform.monitor import _config_loader as cl
from hft_platform.monitor._types import WatchlistSymbol

_ENV_NAMES = (
    "HFT_WATCHLIST_PATH",
    "HFT_SYMBOLS_PATH",
    "HFT_MONITOR_SOURCE",
    "HFT_MONITOR_BATCH_LIMIT_PER_SYMBOL",
    "HFT_MONITOR_REPLAY_TICKS",
    "HFT_MONITOR_DATA_SOURCE",
)


@pytest.fixture(autouse=True)
def _isolated_environment(monkeypatch):
    for name in _ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        cl,
        "get_ch_config",
        lambda: {"host": "ch.invalid", "port": 8123, "username": "default", "password": "", "database": "hft"},
    )


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_default_paths_come_from_environment(monkeypatch, tmp_path):
    wl = _write(tmp_path / "env_wl.yaml", "symbols:\n  - code: TXFA6\n    alpha_ids: [qi]\n")
    sy = _write(tmp_path / "env_sym.yaml", "symbols:\n  - code: TXFA6\n    name: Big\n    product_type: future\n")
    monkeypatch.setenv("HFT_WATCHLIST_PATH", str(wl))
    monkeypatch.setenv("HFT_SYMBOLS_PATH", str(sy))

    config = cl.load_watchlist()

    assert config.symbols == (WatchlistSymbol(code="TXFA6", name="Big", product_type="future", alpha_ids=("qi",)),)


def test_default_paths_fall_back_to_config_directory(monkeypatch, tmp_path):
    _write(tmp_path / "config" / "watchlist.yaml", "symbols:\n  - code: '2330'\n    alpha_ids: [qi]\n")
    _write(tmp_path / "config" / "symbols.yaml", "symbols:\n  - code: '2330'\n    name: TSMC\n")
    monkeypatch.chdir(tmp_path)

    config = cl.load_watchlist()

    assert [(s.code, s.name, s.product_type) for s in config.symbols] == [("2330", "TSMC", "stock")]


def test_missing_watchlist_file_raises_file_not_found(tmp_path):
    missing = tmp_path / "nope.yaml"

    with pytest.raises(FileNotFoundError, match="Watchlist not found") as info:
        cl.load_watchlist(missing, tmp_path / "symbols.yaml")

    assert str(missing) in str(info.value)


@pytest.mark.parametrize(
    ("code", "expected"),
    [("2330", "stock"), ("TXFC6", "future"), ("QXO5", "option"), ("ABC", "future")],
)
def test_missing_symbols_file_infers_product_type_and_uses_code_as_name(tmp_path, module_log_sink, code, expected):
    events = module_log_sink(cl)
    wl = _write(tmp_path / "wl.yaml", f"symbols:\n  - code: '{code}'\n    alpha_ids: [qi]\n")

    config = cl.load_watchlist(wl, tmp_path / "absent_symbols.yaml")

    assert config.symbols == (WatchlistSymbol(code=code, name=code, product_type=expected, alpha_ids=("qi",)),)
    fallback = [e for e in events if e["event"] == "symbol_not_in_symbols_yaml_using_fallback"]
    assert fallback and fallback[0]["code"] == code and fallback[0]["product_type"] == expected


@pytest.mark.parametrize("body", ["", "monitor: {}\n", "symbols: []\n"])
def test_watchlist_without_symbols_or_source_is_rejected(tmp_path, body):
    wl = _write(tmp_path / "wl.yaml", body)

    with pytest.raises(ValueError, match="no symbols defined"):
        cl.load_watchlist(wl, tmp_path / "symbols.yaml")


def test_standard_path_skips_empty_code_and_symbols_without_alphas(tmp_path, module_log_sink):
    events = module_log_sink(cl)
    wl = _write(
        tmp_path / "wl.yaml",
        "symbols:\n  - code: ''\n    alpha_ids: [qi]\n  - code: TXFA6\n  - code: TXFB6\n    alpha_ids: [qi]\n",
    )
    sy = _write(
        tmp_path / "sym.yaml",
        "symbols:\n  - code: TXFA6\n    name: A\n  - code: TXFB6\n    name: B\n    product_type: future\n",
    )

    config = cl.load_watchlist(wl, sy)

    assert [s.code for s in config.symbols] == ["TXFB6"]
    assert any(e["event"] == "skipping symbol with empty code" for e in events)
    skipped = [e for e in events if e["event"] == "skipping symbol with no alphas"]
    assert [e["code"] for e in skipped] == ["TXFA6"]


def test_standard_path_uses_default_alpha_ids_when_entry_has_none(tmp_path):
    wl = _write(
        tmp_path / "wl.yaml",
        "monitor:\n  default_alpha_ids: [qi, mm]\nsymbols:\n  - code: TXFA6\n",
    )

    config = cl.load_watchlist(wl, tmp_path / "symbols.yaml")

    assert config.symbols[0].alpha_ids == ("qi", "mm")
    assert config.default_alpha_ids == ("qi", "mm")


def test_all_symbols_invalid_raises_value_error(tmp_path):
    wl = _write(tmp_path / "wl.yaml", "symbols:\n  - code: ''\n    alpha_ids: [qi]\n  - code: TXFA6\n")

    with pytest.raises(ValueError, match="all symbols were invalid"):
        cl.load_watchlist(wl, tmp_path / "symbols.yaml")


def test_symbols_without_any_alpha_ids_are_rejected_even_if_derive_returns_them(monkeypatch, tmp_path):
    monkeypatch.setattr(
        cl,
        "_derive_symbols_from_source",
        lambda *args: [WatchlistSymbol(code="TXFA6", name="A", product_type="future", alpha_ids=())],
    )
    wl = _write(tmp_path / "wl.yaml", "monitor:\n  symbol_source: somewhere.yaml\n")

    with pytest.raises(ValueError, match="no alpha_ids configured"):
        cl.load_watchlist(wl, tmp_path / "symbols.yaml")


def test_explicit_symbols_are_merged_after_auto_derived_ones(tmp_path):
    src = _write(
        tmp_path / "src.yaml",
        "symbols:\n  - code: TXFA6\n    name: Derived\n    product_type: future\n",
    )
    sy = _write(
        tmp_path / "sym.yaml",
        "symbols:\n  - code: TMFB6\n    name: Micro\n    product_type: future\n",
    )
    wl = _write(
        tmp_path / "wl.yaml",
        f"monitor:\n  symbol_source: '{src}'\n  default_alpha_ids: [qi]\n"
        "symbols:\n"
        "  - code: TXFA6\n    alpha_ids: [other]\n"
        "  - code: ''\n    alpha_ids: [other]\n"
        "  - code: TMFB6\n    alpha_ids: [mm]\n"
        "  - code: '2317'\n"
        "  - code: QXO5\n    alpha_ids: [mm]\n",
    )

    config = cl.load_watchlist(wl, sy)

    assert config.symbols == (
        WatchlistSymbol(code="TXFA6", name="Derived", product_type="future", alpha_ids=("qi",)),
        WatchlistSymbol(code="TMFB6", name="Micro", product_type="future", alpha_ids=("mm",)),
        WatchlistSymbol(code="2317", name="2317", product_type="stock", alpha_ids=("qi",)),
        WatchlistSymbol(code="QXO5", name="QXO5", product_type="option", alpha_ids=("mm",)),
    )
    assert config.symbol_source == str(src)


def test_explicit_symbol_without_alphas_is_dropped_when_no_default_alpha_ids(tmp_path):
    src = _write(
        tmp_path / "src.yaml",
        "symbols:\n  - code: TXFA6\n    alpha_ids: [qi]\n    name: Derived\n",
    )
    wl = _write(
        tmp_path / "wl.yaml",
        f"monitor:\n  symbol_source: '{src}'\nsymbols:\n  - code: TXFB6\n",
    )

    config = cl.load_watchlist(wl, tmp_path / "symbols.yaml")

    assert [s.code for s in config.symbols] == ["TXFA6"]


def test_empty_derive_result_falls_back_to_explicit_symbols(tmp_path):
    wl = _write(
        tmp_path / "wl.yaml",
        f"monitor:\n  symbol_source: '{tmp_path / 'gone.yaml'}'\nsymbols:\n  - code: TXFA6\n    alpha_ids: [qi]\n",
    )

    config = cl.load_watchlist(wl, tmp_path / "symbols.yaml")

    assert [s.code for s in config.symbols] == ["TXFA6"]


@pytest.mark.parametrize(
    ("code", "all_codes", "expected"),
    [
        ("A", {"A"}, False),
        ("", set(), False),
        ("TMF16", {"TMF16", "TMF26"}, False),
        ("TMFCX", {"TMFCX", "TMFEX"}, False),
        ("TMFM6", {"TMFM6"}, False),
        ("TMFC6", {"TMFC6", "TMFE6"}, True),
        ("TMFC6", {"TMFC6", "TMFE7"}, False),
        ("TMFL6", {"TMFL6"}, False),
        ("TMFA6", {"TMFA6", "TMFL6"}, True),
    ],
)
def test_is_expired_contract(code, all_codes, expected):
    assert cl._is_expired_contract(code, all_codes) is expected


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("2330", "stock"),
        ("TXFC6", "future"),
        ("mxfc6", "future"),
        ("TMFC6", "future"),
        ("SIA6", "future"),
        ("ZEA6", "future"),
        ("QXO5", "option"),
        ("qxo5", "option"),
        ("QXO", "future"),
        ("ABC", "future"),
    ],
)
def test_infer_product_type(code, expected):
    assert cl._infer_product_type(code) == expected
