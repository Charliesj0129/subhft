"""daily_loss_state.load: absent file is "no state", a wrong shape is an error.

A restored daily-loss document that is quietly accepted in the wrong shape
would hand the validator garbage (or an empty budget), so a malformed document
raises and the boot path fails loud instead of re-granting the day's budget.
"""

from __future__ import annotations

import json

import pytest

from hft_platform.risk import daily_loss_state


def test_load_returns_none_when_no_document_exists(tmp_path):
    assert daily_loss_state.load(tmp_path / "absent.json") is None


@pytest.mark.parametrize(
    "document",
    [
        pytest.param([1, 2, 3], id="top_level_list"),
        pytest.param("a string", id="top_level_string"),
        pytest.param(None, id="top_level_null"),
        pytest.param({}, id="missing_validator"),
        pytest.param({"validator": None}, id="validator_null"),
        pytest.param({"validator": [1]}, id="validator_list"),
        pytest.param({"validator": "state"}, id="validator_string"),
    ],
)
def test_load_rejects_a_document_without_a_validator_mapping(tmp_path, document):
    path = tmp_path / "daily_loss_state.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(ValueError, match="is not a daily loss state document"):
        daily_loss_state.load(path)


def test_load_rejects_malformed_json_instead_of_returning_none(tmp_path):
    path = tmp_path / "daily_loss_state.json"
    path.write_text("{not json", encoding="utf-8")

    with pytest.raises(json.JSONDecodeError):
        daily_loss_state.load(path)


def test_load_returns_a_saved_document_unchanged(tmp_path):
    path = tmp_path / "nested" / "daily_loss_state.json"
    document = {"validator": {"halt_triggered": True, "accumulated": {"s1": -150_000}}, "latch_published": True}

    daily_loss_state.save(document, path)

    assert daily_loss_state.load(path) == document


def test_load_reads_the_environment_path_when_none_is_given(tmp_path, monkeypatch):
    path = tmp_path / "from_env.json"
    path.write_text(json.dumps({"validator": {"halt_triggered": False}}), encoding="utf-8")
    monkeypatch.setenv(daily_loss_state.PATH_ENV, str(path))

    assert daily_loss_state.state_path() == path
    assert daily_loss_state.load() == {"validator": {"halt_triggered": False}}


def test_load_without_argument_returns_none_when_env_path_is_absent(tmp_path, monkeypatch):
    monkeypatch.setenv(daily_loss_state.PATH_ENV, str(tmp_path / "never_written.json"))

    assert daily_loss_state.load() is None
