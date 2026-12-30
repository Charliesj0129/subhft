"""scripts/base_failures.py separates a branch's own test failures from the ones the base already has."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from scripts import base_failures

MODULE = "src/shop/price.py"
TESTS = """
from shop.price import total

def test_mine():
    assert total(2) == 4

def test_old():
    assert total(0) == 1

def test_other_reason():
    assert total(1) == 5
"""


def _git(cwd: Path, *args: str) -> None:
    identity = ["-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", *identity, *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture()
def branch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The base doubles a number; the uncommitted change triples it."""
    (tmp_path / MODULE).parent.mkdir(parents=True)
    (tmp_path / "tests").mkdir()
    (tmp_path / "src/shop/__init__.py").write_text("")
    (tmp_path / MODULE).write_text("def total(n):\n    return n * 2\n")
    (tmp_path / "tests/test_price.py").write_text(TESTS)
    (tmp_path / "pytest.ini").write_text("[pytest]\npythonpath = src\n")
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    (tmp_path / MODULE).write_text("def total(n):\n    return n * 3\n")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _run(*targets: str, base: str = "main") -> int:
    command = [sys.executable, "-m", "pytest", "--no-cov", "-q", "-p", "no:cacheprovider", *targets]
    return base_failures.main(["--base", base, "--", *command])


def test_only_a_failure_with_the_same_reason_is_attributed_to_the_base(branch, capsys):
    assert _run("tests") == 1
    said = capsys.readouterr().out
    assert "FAIL only with your change: tests/test_price.py::test_mine" in said
    assert "FAIL only with your change: tests/test_price.py::test_other_reason" in said
    assert "FAIL also without your change: tests/test_price.py::test_old" in said
    assert (branch / MODULE).read_text().endswith("n * 3\n")


def test_a_new_test_file_is_never_attributed_to_the_base(branch, capsys):
    (branch / "tests/test_new.py").write_text("def test_new():\n    assert False\n")
    assert _run("tests/test_new.py") == 1
    assert "FAIL 1 only with your change, 0 also without it" in capsys.readouterr().out


def test_an_unknown_base_keeps_the_failure_and_says_it_was_not_compared(branch, capsys):
    assert _run("tests", base="no-such-ref") == 1
    said = capsys.readouterr().out
    assert "not compared with no-such-ref" in said and "also without your change" not in said


def test_passing_tests_are_not_run_again(branch, capsys):
    (branch / MODULE).write_text("def total(n):\n    return {2: 4, 0: 1, 1: 5}[n]\n")
    assert _run("tests") == 0
    assert "your change" not in capsys.readouterr().out


def test_a_parameter_with_a_dash_stays_in_its_id():
    output = (
        "FAILED tests/a.py::test_p[x - old] - boom\nFAILED tests/a.py::test_p[x - new]\nERROR tests/b.py - bad - end\n"
    )
    assert base_failures.failures(output) == {
        "tests/a.py::test_p[x - old]": "boom",
        "tests/a.py::test_p[x - new]": "",
        "tests/b.py": "bad - end",
    }
