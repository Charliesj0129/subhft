"""Contract tests for the historical task benchmark harness (agent_bench/bench.py)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("htb_bench", ROOT / "agent_bench" / "bench.py")
bench = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bench)


def test_prune_decision_keeps_larger_set_only_at_two_point_margin():
    assert bench.prune_decision({"A": 9.0, "C": 7.0}, "A", "C") is True
    assert bench.prune_decision({"A": 8.9, "C": 7.0}, "A", "C") is False
    assert bench.prune_decision({"A": 10.0, "C": 10.0}, "A", "C") is False


def test_module_key_strips_test_names_to_the_hidden_module():
    assert bench._module("tests.unit.test_zz_htb_hidden_3.TestX::test_y") == "test_zz_htb_hidden_3"
    assert bench._module("::tests.unit.test_zz_htb_hidden_0") == "test_zz_htb_hidden_0"


def test_active_tasks_are_validated_and_name_a_real_commit():
    tasks = sorted((ROOT / "agent_bench" / "tasks").glob("*.yaml"))
    assert tasks
    for path in tasks:
        task = yaml.safe_load(path.read_text())
        assert task["id"] == path.stem
        assert task["discriminating_tests"], path.name
        assert "regression_tests" in task, path.name
        assert task.get("leaks") == [], path.name
        assert task["prompt"].strip()
        assert len(task["source_commit"]) >= 7


def test_exports_strip_the_benchmark_and_its_reports():
    assert "agent_bench" in bench.EXPORT_EXCLUDE
    assert "docs/agent-harness" in bench.EXPORT_EXCLUDE


def test_bench_cli_rejects_an_unknown_subcommand(capsys):
    import pytest

    with pytest.raises(SystemExit) as exc:
        bench.main(["nope"])
    assert exc.value.code == 2
