"""The removal check catches the recorded strategies deploy that left a contract family without a symbol."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("check_config_removals", ROOT / "scripts/check_config_removals.py")
assert _spec and _spec.loader
ccr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ccr)

FAMILY = {"product": "FUTURE", "root": "TMF", "family": "R1"}


def _strategy(**extra: object) -> dict:
    return {"strategies": [{"id": "R47_MAKER_TMF", "enabled": True, "contract_families": [FAMILY], **extra}]}


def _symbols(*codes: str) -> dict:
    return {"symbols": [{"code": code} for code in codes]}


def _tree(root: Path, strategies: dict, symbols: dict) -> Path:
    for name, document in ((ccr.STRATEGIES, strategies), (ccr.SYMBOLS, symbols)):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(yaml.safe_dump(document), encoding="utf-8")
    return root


def test_incident_20260823_seed_symbol_removed_from_a_family_bound_strategy(tmp_path: Path, capsys) -> None:
    old = _tree(tmp_path / "old", _strategy(symbols=["TMFE6"]), _symbols("TMFR1"))
    new = _tree(tmp_path / "new", _strategy(), _symbols("TMFR1"))
    assert ccr.main(["--root", str(new), "--base-dir", str(old)]) == 1
    out = capsys.readouterr().out
    assert f"REMOVED {ccr.STRATEGIES}: strategies[R47_MAKER_TMF].symbols[TMFE6]" in out
    finding = (
        "strategy R47_MAKER_TMF: the last static symbol is removed; its contract family has no symbol until it binds"
    )
    assert f"FINDING {finding}" in out
    assert ccr.main(["--root", str(new), "--base-dir", str(old), "--accept", finding]) == 0


def test_family_root_removed_from_the_symbol_list() -> None:
    old = {ccr.STRATEGIES: _strategy(), ccr.SYMBOLS: _symbols("TMFR1", "TXFR1")}
    new = {ccr.STRATEGIES: _strategy(), ccr.SYMBOLS: _symbols("TXFR1")}
    assert ccr.orphaned(old, new) == [
        f"strategy R47_MAKER_TMF: contract family TMF has no symbol left in {ccr.SYMBOLS}"
    ]


def test_named_symbol_family_and_file_removals() -> None:
    old = {ccr.STRATEGIES: _strategy(), ccr.SYMBOLS: _symbols("A1")}
    named = {"strategies": [{"id": "S", "symbols": ["A1"]}]}
    assert ccr.orphaned(old, {ccr.STRATEGIES: named, ccr.SYMBOLS: _symbols()}) == [
        f"strategy R47_MAKER_TMF: the enabled strategy is removed from {ccr.STRATEGIES}",
        f"strategy S: still names A1, which is removed from {ccr.SYMBOLS}",
    ]
    unbound = {"strategies": [{"id": "R47_MAKER_TMF"}]}
    assert ccr.orphaned(old, {ccr.STRATEGIES: unbound, ccr.SYMBOLS: _symbols("A1")}) == [
        "strategy R47_MAKER_TMF: the last contract family is removed and no symbol is left"
    ]
    assert ccr.orphaned(old, {ccr.STRATEGIES: _strategy()}) == [f"{ccr.SYMBOLS}: the file is removed"]


def test_disabled_strategy_and_harmless_removal_pass() -> None:
    old = {ccr.STRATEGIES: _strategy(symbols=["TMFE6"]), ccr.SYMBOLS: _symbols("TMFR1", "Z9")}
    new = {ccr.STRATEGIES: _strategy(enabled=False), ccr.SYMBOLS: _symbols("TMFR1")}
    assert ccr.orphaned(old, new) == []


def test_git_base_compares_the_ref_with_the_working_tree(tmp_path: Path) -> None:
    for name in ccr.FILES:
        if (ROOT / name).is_file():
            (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / name, tmp_path / name)
    for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "base"]):
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.hooksPath=/dev/null"]
        subprocess.run(["git", "-C", str(tmp_path), *identity, *args], check=True)
    assert ccr.main(["--root", str(tmp_path), "--base", "HEAD"]) == 0
    (tmp_path / ccr.SYMBOLS).unlink()
    assert ccr.main(["--root", str(tmp_path), "--base", "HEAD"]) == 1
    assert ccr.main(["--root", str(tmp_path), "--base", "no-such-ref"]) == 2


def _bound(root: str, name: str = "R47_MAKER_TMF", **extra: object) -> dict:
    families = [{**FAMILY, "root": root, "product": "OPTION" if root == "TXO" else "FUTURE"}]
    entry = {"id": name, "module": "m", "class": "C", "contract_families": families, **extra}
    return {ccr.STRATEGIES: {"strategies": [entry]}, ccr.SYMBOLS: _symbols("TMFR1", "TXFF6", "TXFR1", "TXO40900U6")}


def test_family_root_changed_to_one_no_symbol_has() -> None:
    message = "strategy R47_MAKER_TMF: contract family {} has no symbol left in " + ccr.SYMBOLS
    for root in ("TMFX", "TM"):
        assert ccr.orphaned(_bound("TMF"), _bound(root)) == [message.format(root)]
    assert ccr.orphaned(_bound("TMF"), _bound("TXF")) == []
    assert ccr.orphaned(_bound("TMF"), _bound("TXO")) == []
    assert ccr.orphaned(_bound("TMFX"), _bound("TMFX")) == []  # not something this change removed


def test_strategies_file_emptied() -> None:
    gone = [f"strategy R47_MAKER_TMF: the enabled strategy is removed from {ccr.STRATEGIES}"]
    for document in (None, {"strategies": []}, {"strategies": None}):
        assert ccr.orphaned(_bound("TMF"), {**_bound("TMF"), ccr.STRATEGIES: document}) == gone
    assert ccr.orphaned(_bound("TMF", enabled=False), {**_bound("TMF"), ccr.STRATEGIES: None}) == []


def test_renamed_strategy_that_loses_its_contract_family() -> None:
    renamed = _bound("TMF", "R47_NEW")
    assert ccr.orphaned(_bound("TMF"), renamed) == []
    del renamed[ccr.STRATEGIES]["strategies"][0]["contract_families"]
    assert ccr.orphaned(_bound("TMF"), renamed) == [
        "strategy R47_NEW: the last contract family is removed and no symbol is left"
    ]


def test_symbol_tag_that_no_symbol_has_any_more() -> None:
    def version(strategy: dict, *tags: str) -> dict:
        symbols = {"symbols": [{"code": "A1", "tags": list(tags)}]}
        return {ccr.STRATEGIES: {"strategies": [{"id": "S", **strategy}]}, ccr.SYMBOLS: symbols}

    for strategy in ({"symbol_tags": ["TW50"]}, {"symbols": ["tag:tw50|other"]}):
        found = ccr.orphaned(version(strategy, "tw50", "other"), version(strategy, "other"))
        assert f"strategy S: no symbol in {ccr.SYMBOLS} has the tag tw50" in found
        assert ccr.orphaned(version(strategy, "tw50", "other", "x"), version(strategy, "tw50", "other")) == []


def test_each_family_of_one_root_has_its_own_label() -> None:
    families = [{**FAMILY, "family": "R1"}, {**FAMILY, "family": "R2"}]
    removed = ccr.flatten({"contract_families": families}) - ccr.flatten({"contract_families": families[:1]})
    assert "contract_families[FUTURE:TMF:R2]" in removed
    twice = ccr.flatten({"a": [FAMILY, FAMILY]}) - ccr.flatten({"a": [FAMILY]})
    assert "a[FUTURE:TMF:R1#2]" in twice


def test_loops_fees_and_symbol_list_removals_are_listed(tmp_path: Path, capsys) -> None:
    before = {
        "config/loops/r47.yaml": "loop_id: r47\nbroker: shioaji\n",
        "config/loops/r47.symbols.yaml": "symbols: []\n",
        "config/base/fees/futures.yaml": "symbol_map: {TMF: XMT, TXF: TX}\n",
        "config/symbols.list": "# c\n@include examples/a.list\nTMF@front tags=tmf\nTXF@front\n",
        "config/examples/a.list": "2330\n2317\n",
        "config/risk.yaml": "daily_loss_limit: 1\n",
    }
    after = {
        "config/loops/r47.yaml": "loop_id: r47\n",
        "config/base/fees/futures.yaml": "symbol_map: {TXF: TX}\n",
        "config/symbols.list": "@include examples/a.list\nTXF@front\n",
        "config/examples/a.list": "2330\n",
    }
    for side, files in (("old", before), ("new", after)):
        for name, text in files.items():
            (tmp_path / side / name).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / side / name).write_text(text, encoding="utf-8")
    argv = ["--root", str(tmp_path / "new"), "--base-dir", str(tmp_path / "old")]
    assert ccr.main(argv) == 0
    removed = {line for line in capsys.readouterr().out.splitlines() if line.startswith("REMOVED")}
    assert removed == {
        "REMOVED config/loops/r47.yaml: broker",
        "REMOVED config/base/fees/futures.yaml: symbol_map.TMF",
        "REMOVED config/symbols.list: [TMF@front tags=tmf]",
        "REMOVED config/symbols.list: [2317]",
    }
    (tmp_path / "new/config/loops/r47.yaml").unlink()
    assert ccr.main(argv) == 1
    assert "FINDING config/loops/r47.yaml: the file is removed" in capsys.readouterr().out


@pytest.mark.parametrize("gone", [("TMFR1",), ("TMFR1", "TMFR2")])
def test_a_family_needs_its_own_continuous_code(tmp_path: Path, capsys: pytest.CaptureFixture[str], gone) -> None:
    """Today's symbols without TMFR1: the expired TMFD6 has the root, but R1 is bound through TMFR1 alone."""
    symbols = yaml.safe_load((ROOT / ccr.SYMBOLS).read_text(encoding="utf-8"))
    strategies = yaml.safe_load((ROOT / ccr.STRATEGIES).read_text(encoding="utf-8"))
    kept = {"symbols": [s for s in symbols["symbols"] if s.get("code") not in gone]}
    old, new = _tree(tmp_path / "old", strategies, symbols), _tree(tmp_path / "new", strategies, kept)
    assert "TMFD6" in ccr._codes(kept)

    assert ccr.main(["--root", str(new), "--base-dir", str(old)]) == 1
    out = capsys.readouterr().out
    assert "FINDING strategy R47_MAKER_TMF: TMFR1, the continuous code of its contract family, is not in" in out
    assert "point value" in out


def test_only_the_continuous_code_of_the_bound_family_is_needed() -> None:
    old = {ccr.STRATEGIES: _strategy(), ccr.SYMBOLS: _symbols("TMFR1", "TMFR2", "TMFF6")}
    assert ccr.orphaned(old, {**old, ccr.SYMBOLS: _symbols("TMFR1")}) == []

    second = _strategy(contract_families=[{**FAMILY, "family": "R2"}])
    found = ccr.orphaned(old, {ccr.STRATEGIES: second, ccr.SYMBOLS: _symbols("TMFR1")})
    assert [line for line in found if "TMFR2, the continuous code" in line] == found != []
    absent = {ccr.STRATEGIES: _strategy(), ccr.SYMBOLS: _symbols("TMFF6")}
    assert ccr.orphaned(absent, absent) == []


@pytest.mark.parametrize(
    "params", [{"subscribe_symbols": ["TMFR1"]}, {"trade_symbol": "TMFR1"}, {"legs": [{"code": "TMFR1|TXFR1"}]}]
)
def test_a_symbol_named_in_a_parameter_is_still_named(params: dict) -> None:
    strategies = {"strategies": [{"id": "S", "symbols": ["TXFR1"], "params": params}]}
    old = {ccr.STRATEGIES: strategies, ccr.SYMBOLS: _symbols("TMFR1", "TXFR1")}
    new = {ccr.STRATEGIES: strategies, ccr.SYMBOLS: _symbols("TXFR1")}
    assert ccr.orphaned(old, new) == [f"strategy S: still names TMFR1, which is removed from {ccr.SYMBOLS}"]


@pytest.mark.parametrize("name", ["subscribe_symbols", "symbols"])
def test_the_only_symbol_can_stand_in_a_parameter(name: str) -> None:
    old = {ccr.STRATEGIES: {"strategies": [{"id": "S", "params": {name: ["2330"]}}]}, ccr.SYMBOLS: _symbols("2330")}
    new = {ccr.STRATEGIES: {"strategies": [{"id": "S", "params": {}}]}, ccr.SYMBOLS: _symbols("2330")}
    assert len(ccr.orphaned(old, new)) == 1
    assert ccr.orphaned(old, old) == []


@pytest.mark.parametrize("symbols", [[], [""], [None], [" "]])
def test_a_blank_symbol_is_no_symbol(symbols: list) -> None:
    found = ccr.orphaned(_bound("TMF", symbols=["TMFR1"]), _bound("TMF", symbols=symbols))
    assert found == [
        "strategy R47_MAKER_TMF: the last static symbol is removed; its contract family has no symbol until it binds"
    ]


@pytest.mark.parametrize(
    ("root", "after", "lost"),
    [
        ("TMF", ["TXF@front tags=a"], True),
        ("TMF", ["TMFR1,FUT"], False),
        ("TXO", ["TXF@front"], True),
        ("TXO", ["OPT@TXO@near@ATM+/-10"], False),
    ],
)
def test_a_family_needs_an_entry_in_the_symbol_list(root: str, after: list[str], lost: bool) -> None:
    before = ["TMF@front exchange=FUT", "TXF@front", "OPT@TXO@near@ATM+/-50 exchange=OPT"]
    found = ccr.orphaned({**_bound(root), ccr.SYMBOL_LIST: before}, {**_bound(root), ccr.SYMBOL_LIST: after})
    message = f"strategy R47_MAKER_TMF: contract family {root} has no entry left in {ccr.SYMBOL_LIST}"
    assert found == ([message] if lost else [])


@pytest.mark.parametrize(
    ("after", "lost"), [("TMF@next", True), ("TMFF6", True), ("TMF@front tags=a", False), ("TMFR1,FUT", False)]
)
def test_the_month_a_family_trades_must_stay_in_the_symbol_list(after: str, lost: bool) -> None:
    before = {**_bound("TMF"), ccr.SYMBOL_LIST: ["TMF@front exchange=FUT", "TMF@next"]}
    found = ccr.orphaned(before, {**_bound("TMF"), ccr.SYMBOL_LIST: [after]})
    message = f"strategy R47_MAKER_TMF: the month of TMFR1 has no entry left in {ccr.SYMBOL_LIST}"
    assert found == ([message] if lost else [])


@pytest.mark.parametrize(
    ("symbols", "unknown"), [(["2333X"], True), (["TXFR1"], False), (["2317"], False), (["tag:x", "TXF@front"], False)]
)
def test_a_strategy_that_moves_to_a_code_no_file_has(symbols: list[str], unknown: bool) -> None:
    before = {**_bound("TMF", symbols=["TMFR1"]), ccr.SYMBOL_LIST: ["2317", "TXF@front"]}
    found = ccr.orphaned(before, {**_bound("TMF", symbols=symbols), ccr.SYMBOL_LIST: ["2317", "TXF@front"]})
    message = "strategy R47_MAKER_TMF: names 2333X, which is in no symbols file"
    assert [text for text in found if "no symbols file" in text] == ([message] if unknown else [])
