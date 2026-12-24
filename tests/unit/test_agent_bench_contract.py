"""Contract tests for the historical task benchmark harness (agent_bench/bench.py)."""

from __future__ import annotations

import importlib.util
import json
import os
import py_compile
import subprocess
import sys
from pathlib import Path

import pytest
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
    with pytest.raises(SystemExit) as exc:
        bench.main(["nope"])
    assert exc.value.code == 2


def test_hidden_test_must_run_on_every_repetition(tmp_path, monkeypatch):
    ok = {"probe": (True, "")}
    both = {**ok, "sometimes": (True, "")}
    for order in ((ok, both), (both, ok)):
        results = iter(order)
        monkeypatch.setattr(bench, "run_hidden", lambda *_: next(results))
        with pytest.raises(RuntimeError, match="different tests"):
            bench.run_hidden_repeated(tmp_path, tmp_path, tmp_path / "report.xml", 2)


def test_one_failure_is_preserved_across_repetitions(tmp_path, monkeypatch):
    results = iter([{"probe": (ok, "" if ok else "first failure")} for ok in (True, False, True)])
    monkeypatch.setattr(bench, "run_hidden", lambda *_: next(results))
    merged = bench.run_hidden_repeated(tmp_path, tmp_path, tmp_path / "report.xml", 3)
    assert merged == {"probe": (False, "first failure")}


def test_no_hidden_files_cannot_fall_back_to_running_the_whole_suite(tmp_path, monkeypatch):
    monkeypatch.setattr(bench, "pytest", lambda *_: pytest.fail("unbounded test discovery"))
    with pytest.raises(RuntimeError, match="no hidden"):
        bench.run_hidden(tmp_path, tmp_path / "missing", tmp_path / "report.xml")


def _fake_pytest(monkeypatch, status, body):
    def run(argv, **kwargs):
        report = next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--junitxml="))
        if body is not None:
            Path(report).write_text(f"<testsuite>{body}</testsuite>")
        return subprocess.CompletedProcess(argv, status)

    monkeypatch.setattr(bench.subprocess, "run", run)


PASS = '<testcase classname="suite" name="probe"/>'
FAIL = '<testcase classname="suite" name="probe"><failure message="failed"/></testcase>'


@pytest.mark.parametrize(
    ("status", "body"),
    [(1, None), (0, ""), (0, FAIL), (1, PASS), (3, PASS), (0, FAIL + PASS), (0, "<testcase>")],
)
def test_unreliable_pytest_evidence_stops_scoring(tmp_path, monkeypatch, status, body):
    xml = tmp_path / "report.xml"
    xml.write_text(f"<testsuite>{PASS}</testsuite>")
    _fake_pytest(monkeypatch, status, body)
    with pytest.raises(RuntimeError, match="pytest"):
        bench.pytest(tmp_path, ["test_probe.py"], xml)


def test_skips_are_neither_hidden_passes_nor_evidence_of_a_bug(tmp_path, monkeypatch):
    _fake_pytest(monkeypatch, 0, '<testcase classname="suite" name="probe"><skipped/></testcase>')
    before = bench.pytest(tmp_path, ["test_probe.py"], tmp_path / "report.xml")
    after = {"suite::probe": (True, "")}
    assert bench.hidden_score(before, list(after), []) == (0.0, 1.0)
    assert bench.discriminating({}, before, after)[0] == []


def test_scoring_reads_the_actual_source_after_an_equal_size_edit(tmp_path, monkeypatch):
    """Use a real interpreter with a deliberately stale timestamp-based pyc."""
    (tmp_path / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    monkeypatch.delenv("PYTHONPYCACHEPREFIX", raising=False)
    module = tmp_path / "rule.py"
    module.write_text("ANSWER = 1\n")
    stamp = 1_700_000_000
    os.utime(module, (stamp, stamp))
    py_compile.compile(str(module), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
    module.write_text("ANSWER = 2\n")
    os.utime(module, (stamp, stamp))
    (tmp_path / "test_rule.py").write_text("from rule import ANSWER\n\ndef test_rule():\n    assert ANSWER == 2\n")
    assert bench.pytest(tmp_path, ["test_rule.py"], tmp_path / "report.xml") == {"test_rule::test_rule": (True, "")}


def test_a_probe_never_overwrites_a_file_in_the_copy(tmp_path):
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    (hidden / "test_a.py").write_text("a")
    (hidden / "test_b.py").write_text("b")
    existing = tmp_path / "test_zz_htb_hidden_1.py"
    existing.write_text("from the copy")
    with pytest.raises(RuntimeError, match="overwrite"):
        bench.run_hidden(tmp_path, hidden, tmp_path / "report.xml")
    assert existing.read_text() == "from the copy"
    assert not (tmp_path / "test_zz_htb_hidden_0.py").exists()


def test_audit_counts_multiple_results_and_the_tools_that_were_available(tmp_path):
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps([{"id": "run1", "cond": "A"}]))
    events = [
        {"type": "system", "subtype": "init", "tools": ["Grep", "Read"], "skills": ["sample"]},
        {"type": "system", "subtype": "hook_started"},
        {"type": "result", "num_turns": 2, "permission_denials": [{"reason": "private"}]},
        {"type": "result", "num_turns": 3, "permission_denials": [], "total_cost_usd": 0.5},
    ]
    (tmp_path / "run1.jsonl").write_text(chr(10).join(map(json.dumps, events)))
    out = tmp_path / "audit.json"
    assert bench.main(["audit", str(plan), "--workdir", str(tmp_path), "--logs", str(tmp_path), "--out", str(out)]) == 0
    report = json.loads(out.read_text())["run1"]
    assert report["turns"] == 5 and report["cost"] == 0.5
    assert report["permission_denials"] == 1 and report["hook_events"] == 1
    assert report["tools_available"] == ["Grep", "Read"] and report["skills_available"] == 1
    assert "private" not in out.read_text()


def test_export_leaves_no_tests_that_import_the_withheld_benchmark(tmp_path, monkeypatch):
    source = tmp_path / "source"
    (source / "tests/unit").mkdir(parents=True)
    (source / "agent_bench").mkdir()
    (source / "agent_bench/bench.py").touch()
    (source / "tests/unit/test_product.py").touch()
    (source / "tests/unit/test_agent_bench_contract.py").touch()
    subprocess.run(["git", "init", "-q"], cwd=source, check=True)
    subprocess.run(["git", "add", "."], cwd=source, check=True)
    tree = subprocess.check_output(["git", "write-tree"], cwd=source, text=True).strip()
    monkeypatch.setattr(bench, "REPO", source)
    dest = tmp_path / "export"
    bench.export(tree, dest)
    assert sorted(p.name for p in (dest / "tests/unit").iterdir()) == ["test_product.py"]
    assert not (dest / "agent_bench").exists()


def test_grading_rejects_xml_doctype(tmp_path):
    report = tmp_path / "report.xml"
    report.write_text(f"<!DOCTYPE testsuite><testsuite>{PASS}</testsuite>")
    with pytest.raises(RuntimeError, match="pytest"):
        bench._read_junit(report, 0)
