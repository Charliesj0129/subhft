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


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that rejects a mapping with the same key twice; PyYAML keeps the last value silently."""


def _construct_unique_mapping(loader: _UniqueKeyLoader, node: yaml.MappingNode, deep: bool = False) -> dict:
    seen = set()
    for key_node, _value in node.value:
        if key_node.tag == "tag:yaml.org,2002:merge":
            continue
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, (str, int, float, bool, type(None))):
            key = repr(key)
        if key in seen:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping", node.start_mark, f"duplicate key {key!r}", key_node.start_mark
            )
        seen.add(key)
    return yaml.SafeLoader.construct_mapping(loader, node, deep=deep)


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping)


def _yaml_parse_errors(paths: list[str]) -> list[str]:
    errors = []
    for rel in paths:
        path = REPO_ROOT / rel
        if not path.is_file():
            continue
        try:
            with path.open(encoding="utf-8") as fh:
                list(yaml.load_all(fh, Loader=_UniqueKeyLoader))
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            where = f":{mark.line + 1}" if mark is not None else ""
            errors.append(f"{rel}{where}: {getattr(exc, 'problem', None) or str(exc).splitlines()[0]}")
    return errors


def _conflict_marker_hook() -> dict:
    config = yaml.safe_load((REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    for repo in config["repos"]:
        for hook in repo["hooks"]:
            if hook["id"] == "conflict-markers":
                return hook
    raise AssertionError("conflict-markers hook missing from .pre-commit-config.yaml")


def _conflict_marker_entry() -> list[str]:
    return shlex.split(_conflict_marker_hook()["entry"])


def test_every_tracked_yaml_file_parses() -> None:
    files = _tracked_yaml_files()
    assert ".pre-commit-config.yaml" in files
    assert _yaml_parse_errors(files) == []


def test_yaml_scan_reports_duplicate_keys_but_allows_merge_keys(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "dup.yaml").write_text("a: 1\nb: 2\na: 3\n", encoding="utf-8")
    (tmp_path / "merge.yaml").write_text("base: &b {x: 1}\nchild:\n  <<: *b\n  y: 2\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "REPO_ROOT", tmp_path)
    errors = _yaml_parse_errors(["dup.yaml", "merge.yaml"])
    assert len(errors) == 1
    assert errors[0] == "dup.yaml:3: duplicate key 'a'"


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


def test_conflict_marker_hook_is_wired_to_run_on_every_commit() -> None:
    config = yaml.safe_load((REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    assert "exclude" not in config
    assert "files" not in config
    assert set(config.get("default_stages", ["pre-commit"])) & {"pre-commit", "commit"}
    hook = _conflict_marker_hook()
    assert hook.get("pass_filenames", True) is True
    assert hook["language"] == "system"
    assert {"python", "markdown", "yaml"} <= set(hook["types_or"])
    assert "exclude" not in hook
    assert "files" not in hook
    assert set(hook.get("stages", ["pre-commit"])) & {"pre-commit", "commit"}


def _run_hook(entry: list[str], files: list[Path]) -> int:
    return subprocess.run([*entry, *map(str, files)], capture_output=True, text=True).returncode


def test_conflict_marker_hook_blocks_each_marker_in_any_argument_position(tmp_path: Path) -> None:
    entry = _conflict_marker_entry()
    clean = tmp_path / "clean.py"
    clean.write_text("x = 1\n", encoding="utf-8")
    for marker in ("<<<<<<< HEAD", "=======", ">>>>>>> feature", "||||||| base", "=======\r", "=======\t"):
        marked = tmp_path / "marked.py"
        marked.write_text(f"a = 1\n{marker}\nb = 2\n", encoding="utf-8")
        assert _run_hook(entry, [marked]) == 1, marker
        assert _run_hook(entry, [clean, marked]) == 1, marker


def test_conflict_marker_hook_allows_headings_rules_and_comparisons(tmp_path: Path) -> None:
    entry = _conflict_marker_entry()
    doc = tmp_path / "doc.md"
    doc.write_text("Title\n=====\n\n========\n\ntext <<<<<<<< not a marker\n|||||||\n|a|b|\n", encoding="utf-8")
    code = tmp_path / "code.py"
    code.write_text("ok = a == b\nshift = 1 << 7\n", encoding="utf-8")
    assert _run_hook(entry, [doc, code]) == 0


def test_conflict_marker_hook_fails_closed_when_a_file_cannot_be_read(tmp_path: Path) -> None:
    entry = _conflict_marker_entry()
    clean = tmp_path / "clean.py"
    clean.write_text("x = 1\n", encoding="utf-8")
    assert _run_hook(entry, [clean, tmp_path / "missing.py"]) != 0


def test_conflict_marker_hook_accepts_every_tracked_file_it_would_scan() -> None:
    out = subprocess.run(
        ["git", "ls-files", "-z", "--", "*.py", "*.md", "*.yml", "*.yaml"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
    ).stdout.decode()
    files = [REPO_ROOT / p for p in out.split("\0") if p and (REPO_ROOT / p).is_file()]
    entry = _conflict_marker_entry()
    for start in range(0, len(files), 500):
        assert _run_hook(entry, files[start : start + 500]) == 0
