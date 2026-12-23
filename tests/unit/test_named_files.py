"""Naming files on the pytest command line collects exactly those files, without listing the rest."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from tests.named_files import named_files

ROOT = Path(__file__).resolve().parents[2]
ONE = "tests/unit/test_named_files.py"
TWO = "tests/unit/test_fast_yaml.py"


def _collected(*args: str, cwd: Path = ROOT) -> set[str]:
    command = [sys.executable, "-m", "pytest", "--no-cov", "-q", "--co", "-p", "no:cacheprovider", *args]
    done = subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 0, done.stdout + done.stderr
    return {line for line in done.stdout.splitlines() if "::" in line}


def test_named_files_and_one_node_are_collected_and_nothing_else():
    node = f"{TWO}::test_tricky_values_keep_their_types"
    found = _collected(ONE, node)
    assert node in found
    assert {name.partition("::")[0] for name in found} == {ONE, TWO}
    assert len([name for name in found if name.startswith(TWO)]) == 1


def test_a_start_directory_other_than_the_root_works():
    assert _collected("test_fast_yaml.py", cwd=ROOT / "tests/unit") == _collected(TWO)


@pytest.mark.parametrize("args", [["tests/unit/hotpath"], [ONE, "tests/unit/hotpath"], ["tests.unit.test_x"], []])
def test_a_directory_or_a_module_name_turns_it_off(args):
    assert named_files(args, ROOT) is None
