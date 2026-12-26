"""The configuration wizard, driven by scripted answers, writes what the operator chose."""

from __future__ import annotations

import ast
import json

import pytest
import yaml

from hft_platform.config import wizard


@pytest.fixture
def answer(tmp_path, monkeypatch):
    """Run inside an empty directory and reply to each prompt from a fixed script."""
    monkeypatch.chdir(tmp_path)
    prompts: list[str] = []

    def script(*replies: str) -> list[str]:
        remaining = list(replies)

        def read(prompt: str) -> str:
            prompts.append(prompt)
            assert remaining, f"unexpected prompt: {prompt}"
            return remaining.pop(0)

        monkeypatch.setattr("builtins.input", read)
        return prompts

    return script


def test_blank_reply_takes_the_default_and_an_invalid_option_is_asked_again(answer, capsys):
    prompts = answer("", "maybe", " N ")

    assert wizard.get_input("Max", "10") == "10"
    assert wizard.get_input("Kill", "Y", ["Y", "N"]) == "N"
    assert prompts[0] == "Max (default: 10): "
    assert prompts[1] == "Kill (default: Y) [Y/N]: "
    assert "Invalid option. Please choose from: Y, N" in capsys.readouterr().out


def test_blank_reply_without_a_default_is_asked_again(answer):
    prompts = answer("", "2330")

    assert wizard.get_input("Code") == "2330"
    assert len(prompts) == 2


@pytest.mark.parametrize(
    "replies, codes",
    [(("1", " 2330, ,2317 "), ["2330", "2317"]), (("2", "4"), ["2603", "2609", "2615"])],
    ids=["manual", "preset"],
)
def test_universe_holds_the_chosen_symbols_on_tse(answer, replies, codes):
    answer(*replies)

    assert wizard.configure_universe() == [{"code": code, "exchange": "TSE"} for code in codes]


def test_universe_from_a_file_uses_the_symbol_list(answer, tmp_path):
    (tmp_path / "symbols.list").write_text("2330,TSE\n2317,TSE\n")
    answer("3", "symbols.list")

    assert [entry["code"] for entry in wizard.configure_universe()] == ["2330", "2317"]


def test_an_unreadable_symbol_list_selects_nothing_and_says_why(answer, capsys):
    answer("3", "absent.list")

    assert wizard.configure_universe() == []
    out = capsys.readouterr().out
    assert "Symbol list errors:" in out
    assert "No symbols loaded" in out


@pytest.mark.parametrize("reply, enabled", [("y", True), ("n", False)])
def test_risk_limits_are_read_as_integers(answer, reply, enabled):
    answer("3", "5000", reply)

    assert wizard.configure_risk() == {
        "max_position_lots": 3,
        "daily_loss_limit": 5000,
        "kill_switch_enabled": enabled,
    }


@pytest.mark.parametrize(
    "name, module",
    [("simple_mm", "hft_platform.strategies.simple_mm"), ("hft_platform.custom.mine", "hft_platform.custom.mine")],
)
def test_an_existing_strategy_resolves_to_its_module(answer, name, module):
    answer("1", name)

    assert wizard.configure_strategy() == {"id": name, "module": module, "enabled": True}


def test_a_new_strategy_template_is_valid_python_and_is_never_overwritten(answer, tmp_path):
    answer("2", "My Alert", "2", "My Alert")
    path = tmp_path / "src/hft_platform/strategies/my_alert.py"

    config = wizard.configure_strategy()

    assert config == {
        "id": "my_alert",
        "module": "hft_platform.strategies.my_alert",
        "class_name": "MyAlert",
        "enabled": True,
    }
    classes = [node.name for node in ast.parse(path.read_text()).body if isinstance(node, ast.ClassDef)]
    assert classes == ["MyAlert"]
    path.write_text("edited = True\n")
    wizard.configure_strategy()
    assert path.read_text() == "edited = True\n"


_FULL_RUN = ("sim", "1", "2330,2317", "4", "900", "Y", "1", "simple_mm")


def test_saving_writes_the_four_configuration_files(answer, tmp_path, capsys):
    answer(*_FULL_RUN, "Y")

    wizard.run_wizard()

    config = tmp_path / "config"
    assert yaml.safe_load((config / "symbols.yaml").read_text())["symbols"] == [
        {"code": "2330", "exchange": "TSE"},
        {"code": "2317", "exchange": "TSE"},
    ]
    assert yaml.safe_load((config / "risk.yaml").read_text())["max_position_lots"] == 4
    assert yaml.safe_load((config / "strategies.yaml").read_text())["strategies"][0]["id"] == "simple_mm"
    assert json.loads((config / "system.json").read_text()) == {"mode": "sim"}
    assert "Risk: Max 4 lots, Loss Limit $900" in capsys.readouterr().out


def test_declining_to_save_writes_nothing(answer, tmp_path):
    answer(*_FULL_RUN, "N")

    wizard.run_wizard()

    assert list(tmp_path.iterdir()) == []


def test_clear_screen_emits_the_terminal_reset_sequence(capsys):
    wizard.clear_screen()

    assert capsys.readouterr().out == "\033[H\033[J"
