"""The test-collection gate must fail the build on a collection error and cover every tree the repo runs."""

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/check_test_collection.py"


def _run_gate(*paths: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *map(str, paths)], cwd=ROOT, capture_output=True, text=True, timeout=120
    )


def _tree(tmp_path: Path, name: str, body: str) -> Path:
    tree = tmp_path / name
    tree.mkdir()
    (tree / "test_sample.py").write_text(body)
    return tree


def test_collection_error_in_a_test_module_makes_the_gate_exit_1(tmp_path):
    broken = _tree(tmp_path, "broken", "import hft_module_that_does_not_exist\n\n\ndef test_x():\n    assert True\n")
    result = _run_gate(broken)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "test_sample.py" in result.stdout
    assert "(blocking)" in result.stdout


def test_clean_tree_makes_the_gate_exit_0(tmp_path):
    clean = _tree(tmp_path, "clean", "def test_x():\n    assert 1 + 1 == 2\n")
    result = _run_gate(clean)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Test collection OK" in result.stdout


def test_missing_path_is_a_usage_error_exit_2(tmp_path):
    result = _run_gate(tmp_path / "does-not-exist")
    assert result.returncode == 2
    assert "does not exist" in result.stderr


def test_gate_collects_every_test_tree_a_pytest_command_in_the_makefile_or_ci_runs():
    spec = importlib.util.spec_from_file_location("check_test_collection", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    covered = [(ROOT / tree).resolve() for tree in module.DEFAULT_TREES]
    makefile = (ROOT / "Makefile").read_text()
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    run = {
        path
        for text in (makefile, workflow)
        for line in text.splitlines()
        if "pytest" in line
        for path in re.findall(r"\btests/[\w./-]+", line)
    }
    assert {"tests/unit", "tests/integration"} <= {"/".join(p.split("/")[:2]) for p in run}
    uncovered = sorted(p for p in run if not any((ROOT / p).resolve().is_relative_to(c) for c in covered))
    assert uncovered == []
