"""Every test under tests/ is run by a make target that CI calls, or is named here with the reason it is not.

Nine folders of scenario tests ran nowhere until 2026-12-26. Eleven of their tests had failed for weeks, and one of
them showed that every shutdown with an idle recorder waited 65 seconds.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from scripts import research_check

ROOT = Path(__file__).resolve().parents[2]
NOT_IN_CI = {"tests/acceptance": "needs a ClickHouse it may write to: run it with HFT_CLICKHOUSE_HOST set"}


def _test_places(tests: Path) -> set[str]:
    """Each folder directly under tests/ that holds test files, and each test file directly under tests/."""
    found = {path.relative_to(tests).parts[0] for path in tests.rglob("test_*.py")}
    return {f"tests/{name}" for name in found}


def _paths_ci_runs(workflow: str) -> set[str]:
    targets = sorted(set(re.findall(r"\bmake ((?:test|latency|benchmark|research-check)[\w-]*)", workflow)))
    plan = subprocess.run(["make", "-n", *targets], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    commands = [line for line in plan.splitlines() if "pytest" in line]
    if "scripts/research_check.py" in plan:
        commands.extend(research_check.TEST_DIRS)
    return {path.rstrip("/") for line in commands for path in re.findall(r"(?<!=)\btests/[\w./-]+", line)}


def test_every_test_folder_runs_in_ci_or_says_why_not() -> None:
    run = _paths_ci_runs((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    places = _test_places(ROOT / "tests")
    assert {"tests/unit", "tests/integration"} <= run & places
    assert sorted(places - run - NOT_IN_CI.keys()) == []


def test_a_reason_for_a_folder_that_is_gone_or_runs_is_removed() -> None:
    run = _paths_ci_runs((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    assert NOT_IN_CI.keys() <= _test_places(ROOT / "tests") - run


def test_a_new_folder_and_a_new_file_are_both_seen(tmp_path) -> None:
    (tmp_path / "drills/deep").mkdir(parents=True)
    (tmp_path / "drills/deep/test_a.py").write_text("")
    (tmp_path / "test_b.py").write_text("")
    (tmp_path / "helpers").mkdir()
    assert _test_places(tmp_path) == {"tests/drills", "tests/test_b.py"}
