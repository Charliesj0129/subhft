"""StrategyRegistry error isolation and feature-compat optional-feature handling."""

from __future__ import annotations

import sys
import types
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hft_platform.strategy import registry as registry_mod
from hft_platform.strategy.base import BaseStrategy
from hft_platform.strategy.compat import check_strategy_feature_compat
from hft_platform.strategy.registry import StrategyRegistry


class Good(BaseStrategy):
    pass


class Exploding(BaseStrategy):
    def __init__(self, strategy_id, **kwargs):
        raise ValueError("bad params")


@pytest.fixture
def log(monkeypatch):
    spy = MagicMock()
    monkeypatch.setattr(registry_mod, "logger", spy)
    return spy


def write_config(tmp_path, body: str):
    path = tmp_path / "strategies.yaml"
    path.write_text(body)
    return str(path)


def test_a_malformed_entry_stops_loading_but_keeps_the_entries_before_it(tmp_path, log):
    path = write_config(
        tmp_path,
        "strategies:\n  - id: ok\n    module: m\n    class: C\n  - module: m\n    class: C\n  - id: late\n    module: m\n    class: C\n",
    )

    registry = StrategyRegistry(path)

    assert [c.strategy_id for c in registry.configs] == ["ok"]
    log.error.assert_called_once()
    assert log.error.call_args.args[0] == "Failed to load strategy config"
    assert "id" in log.error.call_args.kwargs["error"]


def test_unparseable_yaml_loads_nothing_and_reports_the_error(tmp_path, log):
    registry = StrategyRegistry(write_config(tmp_path, "strategies: [unclosed"))
    assert registry.configs == []
    assert log.error.call_args.args[0] == "Failed to load strategy config"


def test_one_strategy_that_fails_to_construct_does_not_block_the_others(tmp_path, monkeypatch, log):
    module = types.ModuleType("registry_residual_mod")
    module.Good = Good
    module.Exploding = Exploding
    monkeypatch.setitem(sys.modules, "registry_residual_mod", module)
    path = write_config(
        tmp_path,
        "strategies:\n"
        "  - {id: first, module: registry_residual_mod, class: Exploding}\n"
        "  - {id: second, module: registry_residual_mod, class: Good}\n",
    )

    strategies = StrategyRegistry(path).instantiate()

    assert [s.strategy_id for s in strategies] == ["second"]
    log.error.assert_called_once_with("Failed to instantiate strategy", id="first", error="bad params")


def engine(feature_ids):
    return SimpleNamespace(
        feature_set_id=lambda: "set-1",
        schema_version=lambda: 3,
        feature_ids=lambda: feature_ids,
        active_profile_id=lambda: None,
    )


@pytest.mark.parametrize(
    ("runtime_ids", "expected_codes"),
    [
        (("a", "b"), []),
        (("a",), ["optional_feature_missing"]),
        ((), ["required_feature_missing", "optional_feature_missing"]),
    ],
)
def test_required_and_optional_features_are_checked_against_the_runtime_set(runtime_ids, expected_codes):
    strategy = SimpleNamespace(strategy_id="s", required_feature_ids=["a"], optional_feature_ids=["b"])

    issues = check_strategy_feature_compat(strategy, engine(runtime_ids))

    assert [i.code for i in issues] == expected_codes
    levels = {i.code: i.level for i in issues}
    assert levels.get("required_feature_missing", "error") == "error"
    assert levels.get("optional_feature_missing", "warning") == "warning"
