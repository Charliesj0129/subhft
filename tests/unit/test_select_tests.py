"""scripts/select_tests.py finds the test files that use a changed module."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts import select_tests

PRICING = "src/hft_platform/core/pricing.py"


@pytest.fixture()
def tests_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "tests/unit"
    directory.mkdir(parents=True)
    return directory


@pytest.mark.parametrize(
    "line",
    [
        "import hft_platform.core.pricing",
        "from hft_platform.core.pricing import PriceCodec",
        "from hft_platform.core import pricing",
        "patch('hft_platform.core.pricing.PriceCodec')",
    ],
)
def test_every_way_of_using_the_module_is_found(tests_dir, line):
    (tests_dir / "test_uses.py").write_text(line)
    (tests_dir / "test_other.py").write_text("from hft_platform.core import timebase")
    assert select_tests.select(tests_dir.parents[1], [PRICING]) == ["tests/unit/test_uses.py"]


def test_a_changed_test_file_is_listed_and_a_deleted_one_is_not(tests_dir):
    (tests_dir / "test_a.py").write_text("")
    changed = ["tests/unit/test_a.py", "tests/unit/test_gone.py", "docs/x.md"]
    assert select_tests.select(tests_dir.parents[1], changed) == ["tests/unit/test_a.py"]


def test_an_unknown_base_is_an_error_not_an_empty_list(capsys):
    assert select_tests.main(["--base", "no-such-ref"]) == 2
    assert "no-such-ref" in capsys.readouterr().err


def test_a_clone_without_origin_main_selects_for_the_uncommitted_change(tests_dir, monkeypatch, capsys):
    root = tests_dir.parents[1]
    (root / PRICING).parent.mkdir(parents=True)
    (root / PRICING).write_text("x = 1\n")
    (tests_dir / "test_uses.py").write_text("import hft_platform.core.pricing\n")
    identity = ["-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false"]
    for command in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "base"]):
        subprocess.run(["git", *identity, *command], cwd=root, check=True)
    (root / PRICING).write_text("x = 2\n")
    monkeypatch.chdir(root)
    assert select_tests.main([]) == 0
    said = capsys.readouterr()
    assert said.out.split() == ["tests/unit/test_uses.py"] and "only uncommitted changes" in said.err
