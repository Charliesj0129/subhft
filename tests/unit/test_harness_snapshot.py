"""Tests for scripts/harness_snapshot.py: record from a commit, verify, and redact private copies."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from scripts import harness_snapshot as hs

TRACKED = {
    "AGENTS.md": "agents\n",
    "CLAUDE.md": "claude\n",
    ".claude/settings.json": json.dumps({"model": "model-a", "effortLevel": "high"}) + "\n",
    ".claude/context-diet.json": "{}\n",
    ".claude/hooks/a_hook.py": "print('hook')\n",
    "scripts/gates.toml": "[gates]\n",
}


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        check=True,
        capture_output=True,
    )


@pytest.fixture
def harness_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    for rel, text in TRACKED.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


def _record(repo: Path, out: Path, **extra: str) -> dict:
    argv = [
        "record",
        "--repo",
        str(repo),
        "--commit",
        "HEAD",
        "--out",
        str(out),
        "--user-claude-md",
        str(repo / "missing.md"),
        "--skills-dir",
        str(repo / "no-skills"),
    ]
    for key, value in extra.items():
        argv += [f"--{key.replace('_', '-')}", value]
    assert hs.main(argv) == 0
    return json.loads(out.read_text())


def _detached_worktree(repo: Path, where: Path) -> Path:
    _git(repo, "worktree", "add", "--detach", str(where), "HEAD")
    return where


def test_record_hashes_come_from_commit_not_working_tree(harness_repo: Path, tmp_path: Path) -> None:
    (harness_repo / "AGENTS.md").write_text("edited but not committed\n")
    manifest = _record(harness_repo, tmp_path / "m.json")
    hashes = {entry["path"]: entry["sha256"] for entry in manifest["tracked"]}
    assert hashes["AGENTS.md"] == hs.sha256_bytes(TRACKED["AGENTS.md"].encode())
    assert ".claude/hooks/a_hook.py" in hashes
    assert manifest["models"] == {"model": "model-a", "effortLevel": "high"}


def test_verify_passes_in_detached_worktree_at_recorded_commit(harness_repo: Path, tmp_path: Path) -> None:
    manifest = _record(harness_repo, tmp_path / "m.json")
    worktree = _detached_worktree(harness_repo, tmp_path / "wt")
    assert hs.verify(worktree, manifest) == []


def test_verify_fails_when_a_tracked_file_is_altered(harness_repo: Path, tmp_path: Path) -> None:
    manifest = _record(harness_repo, tmp_path / "m.json")
    worktree = _detached_worktree(harness_repo, tmp_path / "wt")
    (worktree / "AGENTS.md").write_text("altered\n")
    assert hs.verify(worktree, manifest) == ["mismatch: AGENTS.md"]


def test_verify_fails_when_a_hook_is_missing(harness_repo: Path, tmp_path: Path) -> None:
    manifest = _record(harness_repo, tmp_path / "m.json")
    worktree = _detached_worktree(harness_repo, tmp_path / "wt")
    (worktree / ".claude/hooks/a_hook.py").unlink()
    assert hs.verify(worktree, manifest) == ["missing: .claude/hooks/a_hook.py"]


def test_verify_fails_when_head_is_not_the_recorded_commit(harness_repo: Path, tmp_path: Path) -> None:
    manifest = _record(harness_repo, tmp_path / "m.json")
    worktree = _detached_worktree(harness_repo, tmp_path / "wt")
    _git(worktree, "commit", "-q", "--allow-empty", "-m", "later")
    problems = hs.verify(worktree, manifest)
    assert len(problems) == 1
    assert problems[0].startswith("HEAD ")


def test_private_copy_is_redacted_and_verified_against_its_store(harness_repo: Path, tmp_path: Path) -> None:
    local = tmp_path / "settings.local.json"
    local.write_text(
        json.dumps(
            {
                "env": {"SOME_VAR": "plain-value"},
                "apiKey": "not-a-real-key",
                "permissions": {"allow": ["Bash(git status:*)"]},
            }
        )
    )
    store = tmp_path / "private"
    manifest = _record(harness_repo, tmp_path / "m.json", private_dir=str(store), local_settings=str(local))
    entry = next(f for f in manifest["private"]["files"] if f["name"] == "project-local-settings")
    stored_text = Path(entry["stored_path"]).read_text()
    assert "not-a-real-key" not in stored_text
    assert "plain-value" not in stored_text
    assert "git status:*" in stored_text
    assert entry["redactions"] == 2
    worktree = _detached_worktree(harness_repo, tmp_path / "wt")
    assert hs.verify(worktree, manifest) == []
    Path(entry["stored_path"]).write_text("{}")
    assert hs.verify(worktree, manifest) == ["mismatch private copy: project-local-settings"]


def test_main_verify_exit_codes_follow_the_snapshot(harness_repo: Path, tmp_path: Path) -> None:
    manifest_path = tmp_path / "m.json"
    _record(harness_repo, manifest_path)
    worktree = _detached_worktree(harness_repo, tmp_path / "wt")
    argv = ["verify", "--worktree", str(worktree), "--manifest", str(manifest_path)]
    assert hs.main(argv) == 0
    (worktree / "scripts/gates.toml").write_text("changed\n")
    assert hs.main(argv) == 1


def test_record_rejects_a_commit_that_does_not_exist(harness_repo: Path) -> None:
    with pytest.raises(hs.SnapshotError):
        hs.resolve_commit(harness_repo, "0000000000000000000000000000000000000000")


@pytest.mark.parametrize(
    ("line", "hidden"),
    [
        ("key sk-ant-api03-" + "Zz9" * 12, True),
        ("github_pat_" + "Ab1" * 12, True),
        ("SHIOAJI_SECRET_KEY=" + "Ab3dEf6hIj9k", True),
        ("Keep tokens out of logs; the secret stays in the vault.", False),
        ("TOKEN=$TOKEN", False),
    ],
)
def test_a_text_line_with_a_secret_is_replaced(line: str, hidden: bool) -> None:
    assert (hs._redact_text(line + "\n", [0]) == "REDACTED\n") == hidden


def test_a_new_hook_file_fails_verify(harness_repo: Path, tmp_path: Path) -> None:
    manifest = _record(harness_repo, tmp_path / "m.json")
    (harness_repo / ".claude/hooks/a_hook").mkdir()
    (harness_repo / ".claude/hooks/a_hook/__init__.py").write_text("allow = True\n")

    assert hs.verify(harness_repo, manifest) == ["not recorded: .claude/hooks/a_hook/__init__.py"]


def test_verify_names_what_it_did_not_compare(
    harness_repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _record(harness_repo, tmp_path / "m.json")
    capsys.readouterr()

    assert hs.main(["verify", "--worktree", str(harness_repo), "--manifest", str(tmp_path / "m.json")]) == 0
    said = capsys.readouterr().out
    assert "0 private copies" in said
    assert "not compared: user-claude-md (absent when recorded)" in said


def test_git_variables_do_not_point_verify_at_another_repository(
    harness_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = _record(harness_repo, tmp_path / "m.json")
    _git(harness_repo, "clone", "-q", str(harness_repo), str(tmp_path / "old"))
    _git(harness_repo, "commit", "-q", "--allow-empty", "-m", "next")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "old/.git"))

    assert any("not the recorded commit" in line for line in hs.verify(harness_repo, manifest))


def test_a_replaced_commit_is_recorded_as_itself(harness_repo: Path, tmp_path: Path) -> None:
    before = _record(harness_repo, tmp_path / "m.json")
    (harness_repo / "AGENTS.md").write_text("other\n")
    _git(harness_repo, "commit", "-qam", "other")
    _git(harness_repo, "replace", before["commit"], "HEAD")

    assert hs.hash_tracked(harness_repo, before["commit"]) == before["tracked"]


def test_a_failed_version_call_is_not_a_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tool = tmp_path / "tool"
    tool.write_text("#!/bin/sh\necho tool 9.9\nexit 3\n")
    tool.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")

    assert hs.cli_version("tool") == "unknown: exit 3"


def test_an_existing_file_gets_the_private_mode(tmp_path: Path) -> None:
    target = tmp_path / "m.json"
    target.write_text("old")
    target.chmod(0o644)
    hs.write_private(target, b"new")

    assert target.stat().st_mode & 0o777 == 0o600


def test_every_line_of_a_private_key_is_replaced() -> None:
    name = "PRIVATE" + " KEY"
    counter = [0]
    text = hs._redact_text(f"a\n-----BEGIN {name}-----\nbody\n-----END {name}-----\nb\n", counter)

    assert text == "a\n" + "REDACTED\n" * 3 + "b\n"
    assert counter == [3]
