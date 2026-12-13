"""Repository configuration files are machine-read; a file that does not parse disables what it configures.

.pre-commit-config.yaml failed to parse on main for weeks (a colon-space inside a plain scalar), so no local hook
ran and nothing noticed. These tests run in CI with the unit suite.
"""

from __future__ import annotations

import shlex
import subprocess
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


def _tracked_yaml_files() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "-z", "--", "*.yml", "*.yaml"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
    ).stdout.decode()
    return [p for p in out.split("\0") if p]


def _yaml_parse_errors(paths: list[str]) -> list[str]:
    errors = []
    for rel in paths:
        path = REPO_ROOT / rel
        if not path.is_file():
            continue
        try:
            with path.open(encoding="utf-8") as fh:
                list(yaml.safe_load_all(fh))
        except yaml.YAMLError as exc:
            errors.append(f"{rel}: {str(exc).splitlines()[0]}")
    return errors


def _conflict_marker_entry() -> list[str]:
    config = yaml.safe_load((REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    for repo in config["repos"]:
        for hook in repo["hooks"]:
            if hook["id"] == "conflict-markers":
                return shlex.split(hook["entry"])
    raise AssertionError("conflict-markers hook missing from .pre-commit-config.yaml")


def test_every_tracked_yaml_file_parses() -> None:
    files = _tracked_yaml_files()
    assert ".pre-commit-config.yaml" in files
    assert _yaml_parse_errors(files) == []


def test_yaml_scan_reports_a_broken_file(tmp_path: Path, monkeypatch) -> None:
    broken = tmp_path / "broken.yaml"
    broken.write_text("entry: bash -c 'echo \"BLOCKED: x\"' || exit 0\nother: [unclosed\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "REPO_ROOT", tmp_path)
    assert len(_yaml_parse_errors(["broken.yaml"])) == 1


def test_pre_commit_config_passes_pre_commit_validation() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "pre_commit", "validate-config", ".pre-commit-config.yaml"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def _run_hook(entry: list[str], files: list[Path]) -> int:
    return subprocess.run([*entry, *map(str, files)], capture_output=True, text=True).returncode


def test_conflict_marker_hook_blocks_each_marker_in_any_argument_position(tmp_path: Path) -> None:
    entry = _conflict_marker_entry()
    clean = tmp_path / "clean.py"
    clean.write_text("x = 1\n", encoding="utf-8")
    for marker in ("<<<<<<< HEAD", "=======", ">>>>>>> feature"):
        marked = tmp_path / "marked.py"
        marked.write_text(f"a = 1\n{marker}\nb = 2\n", encoding="utf-8")
        assert _run_hook(entry, [marked]) == 1, marker
        assert _run_hook(entry, [clean, marked]) == 1, marker


def test_conflict_marker_hook_allows_headings_rules_and_comparisons(tmp_path: Path) -> None:
    entry = _conflict_marker_entry()
    doc = tmp_path / "doc.md"
    doc.write_text("Title\n=====\n\n========\n\ntext <<<<<<<< not a marker\n", encoding="utf-8")
    code = tmp_path / "code.py"
    code.write_text("ok = a == b\nshift = 1 << 7\n", encoding="utf-8")
    assert _run_hook(entry, [doc, code]) == 0
