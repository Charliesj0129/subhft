"""Behavior tests for the Claude Code hook enforcement floor (.claude/hooks/).

Hooks are exercised as subprocesses (stdin JSON -> exit code), matching how the
harness invokes them. Probe verdict 2026-07-14: subagent tool calls carry
`agent_type` in the hook input; main-session calls do not.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

HOOKS = Path(__file__).resolve().parents[2] / ".claude" / "hooks"
TMP = Path("/", "tmp", "claude-1000")


def run_hook(script: str, event: dict, cwd: Path, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(HOOKS / script)],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        cwd=cwd,
        timeout=25,
        env={**os.environ, **env} if env else None,
    )


# --- scope_guard -------------------------------------------------------------

MARKER = {"id": "d1", "allowed": ["src/foo/*.py", "tests/unit/test_foo.py"], "orchestrator_bypass": True}


def _setup_delegation(tmp_path: Path) -> None:
    # Keep project_root() local even when the temporary directory is inside another repository.
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/HEAD").write_text("ref: refs/heads/main\n")
    rt = tmp_path / ".agent/runtime"
    rt.mkdir(parents=True)
    (rt / "active-packet.json").write_text(json.dumps(MARKER))


def test_scope_guard_blocks_subagent_edit_outside_allowlist(tmp_path):
    _setup_delegation(tmp_path)
    ev = {
        "agent_type": "hft-executor",
        "tool_name": "Edit",
        "tool_input": {"file_path": "src/hft_platform/core/pricing.py"},
    }
    r = run_hook("scope_guard.py", ev, tmp_path)
    assert r.returncode == 2 and "scope-guard" in r.stderr


def test_scope_guard_allows_listed_path_during_delegation(tmp_path):
    _setup_delegation(tmp_path)
    ev = {"agent_type": "hft-executor", "tool_name": "Edit", "tool_input": {"file_path": "src/foo/bar.py"}}
    assert run_hook("scope_guard.py", ev, tmp_path).returncode == 0


def test_scope_guard_allows_everything_when_no_delegation_window(tmp_path):
    ev = {"agent_type": "hft-executor", "tool_name": "Write", "tool_input": {"file_path": "src/anything.py"}}
    assert run_hook("scope_guard.py", ev, tmp_path).returncode == 0


def test_scope_guard_lets_orchestrator_bypass(tmp_path):
    _setup_delegation(tmp_path)
    ev = {"tool_name": "Edit", "tool_input": {"file_path": "docs/other.md"}}  # no agent_type = main session
    assert run_hook("scope_guard.py", ev, tmp_path).returncode == 0


# --- git_guard ---------------------------------------------------------------


def test_scope_guard_blocks_subagent_rewriting_runtime_markers(tmp_path):
    # Reviewer F2: the guarded party must not be able to rewrite the guard's marker
    _setup_delegation(tmp_path)
    for target in (".agent/runtime/active-packet.json", ".agent/runtime/commit-allowlist.json"):
        ev = {"agent_type": "hft-executor", "tool_name": "Write", "tool_input": {"file_path": target}}
        r = run_hook("scope_guard.py", ev, tmp_path)
        assert r.returncode == 2, f"marker rewrite allowed: {target}"


def test_scope_guard_blocks_scratchpad_traversal_escape(tmp_path):
    # Reviewer F4: /tmp/claude-.../../../ escape must not bypass the window
    _setup_delegation(tmp_path)
    ev = {
        "agent_type": "hft-executor",
        "tool_name": "Write",
        "tool_input": {"file_path": str(TMP) + "/../../home/x/repo/src/hft_platform/core/pricing.py"},
    }
    assert run_hook("scope_guard.py", ev, tmp_path).returncode == 2


def test_scope_guard_allows_real_scratchpad_paths(tmp_path):
    _setup_delegation(tmp_path)
    ev = {
        "agent_type": "hft-executor",
        "tool_name": "Write",
        "tool_input": {"file_path": str(TMP) + "/session/scratchpad/notes.md"},
    }
    assert run_hook("scope_guard.py", ev, tmp_path).returncode == 0


def test_scope_guard_exact_file_pattern_does_not_grant_prefix_siblings(tmp_path):
    # Reviewer F6: allowlisted tests/unit/test_foo.py must not grant test_foo.py.orig
    _setup_delegation(tmp_path)
    for target in ("tests/unit/test_foo.py.orig", "src/foobar_other.py"):
        ev = {"agent_type": "hft-executor", "tool_name": "Write", "tool_input": {"file_path": target}}
        r = run_hook("scope_guard.py", ev, tmp_path)
        assert r.returncode == 2, f"prefix sibling allowed: {target}"


def test_scope_guard_blocks_absolute_path_outside_allowlist(tmp_path):
    # Reviewer F8: the harness sends ABSOLUTE paths; relpath branch must still block
    _setup_delegation(tmp_path)
    ev = {
        "agent_type": "hft-executor",
        "tool_name": "Edit",
        "tool_input": {"file_path": str(tmp_path / "docs/other.md")},
    }
    assert run_hook("scope_guard.py", ev, tmp_path).returncode == 2


def test_scope_guard_allows_absolute_path_inside_allowlist(tmp_path):
    _setup_delegation(tmp_path)
    ev = {
        "agent_type": "hft-executor",
        "tool_name": "Edit",
        "tool_input": {"file_path": str(tmp_path / "src/foo/bar.py")},
    }
    assert run_hook("scope_guard.py", ev, tmp_path).returncode == 0


# --- discipline_feedback -----------------------------------------------------


def test_discipline_feedback_skips_non_platform_files(tmp_path):
    ev = {"tool_name": "Edit", "tool_input": {"file_path": str(tmp_path / "docs/note.md")}}
    assert run_hook("discipline_feedback.py", ev, tmp_path).returncode == 0


def test_discipline_feedback_fails_open_when_checker_missing(tmp_path):
    # tmp cwd has no scripts/check_discipline.py -> advisory hook must not block
    ev = {"tool_name": "Edit", "tool_input": {"file_path": str(tmp_path / "src/hft_platform/x.py")}}
    assert run_hook("discipline_feedback.py", ev, tmp_path).returncode == 0


def test_discipline_feedback_relays_checker_findings(tmp_path):
    # Reviewer F8: positive path — a failing checker must surface as exit-2 feedback
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/check_discipline.py").write_text(
        "import sys\nprint('CRITICAL: datetime.now in hot path')\nsys.exit(1)\n"
    )
    ev = {"tool_name": "Edit", "tool_input": {"file_path": str(tmp_path / "src/hft_platform/x.py")}}
    r = run_hook("discipline_feedback.py", ev, tmp_path)
    assert r.returncode == 2 and "datetime.now" in r.stderr


def test_a_directory_that_is_no_checkout_does_not_become_the_project_root(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(HOOKS))
    from hook_common import project_root

    (tmp_path / ".git").mkdir()
    below = tmp_path / "a/b"
    below.mkdir(parents=True)
    assert project_root(str(below)) == str(below)
    (tmp_path / ".git/HEAD").write_text("ref: refs/heads/main\n")
    assert project_root(str(below)) == str(tmp_path)
    (tmp_path / "a/.git").write_text("gitdir: elsewhere\n")
    assert project_root(str(below)) == str(tmp_path / "a")


def test_discipline_feedback_judges_a_file_by_the_checkout_it_is_in(tmp_path):
    for name, code in (("here", 1), ("other", 0)):
        (tmp_path / name / "scripts").mkdir(parents=True)
        (tmp_path / name / "scripts/check_discipline.py").write_text(f"import sys\nsys.exit({code})\n")
    ev = {"tool_name": "Edit", "tool_input": {"file_path": str(tmp_path / "other/src/hft_platform/x.py")}}
    assert run_hook("discipline_feedback.py", ev, tmp_path / "here").returncode == 0


# --- commit_audit ------------------------------------------------------------


def _git_repo_with_commit(tmp_path, files):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "base"],
        cwd=tmp_path,
        check=True,
    )
    for f in files:
        p = tmp_path / f
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "c1"],
        cwd=tmp_path,
        check=True,
    )


def test_commit_audit_warns_when_head_exceeds_allowlist(tmp_path):
    _git_repo_with_commit(tmp_path, ["a.md", "b.md"])
    rt = tmp_path / ".agent/runtime"
    rt.mkdir(parents=True)
    (rt / "commit-allowlist.json").write_text(json.dumps({"allowed": ["a.md"]}))
    ev = {"tool_name": "Bash", "tool_input": {"command": "git commit -m c1"}}
    r = run_hook("commit_audit.py", ev, tmp_path)
    assert r.returncode == 2 and "b.md" in r.stderr


def test_commit_audit_silent_without_marker(tmp_path):
    _git_repo_with_commit(tmp_path, ["a.md"])
    ev = {"tool_name": "Bash", "tool_input": {"command": "git commit -m c1"}}
    assert run_hook("commit_audit.py", ev, tmp_path).returncode == 0


def test_commit_audit_silent_when_head_matches_allowlist(tmp_path):
    # Reviewer F8: the within-allowlist quiet path
    _git_repo_with_commit(tmp_path, ["a.md", "b.md"])
    rt = tmp_path / ".agent/runtime"
    rt.mkdir(parents=True)
    (rt / "commit-allowlist.json").write_text(json.dumps({"allowed": ["a.md", "b.md"]}))
    ev = {"tool_name": "Bash", "tool_input": {"command": "git commit -m c1"}}
    assert run_hook("commit_audit.py", ev, tmp_path).returncode == 0


# --- repository-root resolution (2026-12-09) -----------------------------------


def test_scope_guard_blocks_subagent_write_issued_from_a_subdirectory(tmp_path):
    _setup_delegation(tmp_path)
    sub = tmp_path / "tests"
    sub.mkdir()
    event = {
        "agent_type": "hft-executor",
        "cwd": str(sub),
        "tool_input": {"file_path": "unit/test_other.py"},
    }
    r = run_hook("scope_guard.py", event, sub)
    assert r.returncode == 2
    assert "tests/unit/test_other.py" in r.stderr


def test_scope_guard_allows_listed_path_given_relative_to_a_subdirectory(tmp_path):
    _setup_delegation(tmp_path)
    sub = tmp_path / "tests"
    sub.mkdir()
    event = {"agent_type": "hft-executor", "cwd": str(sub), "tool_input": {"file_path": "unit/test_foo.py"}}
    r = run_hook("scope_guard.py", event, sub)
    assert r.returncode == 0, r.stderr


def test_commit_audit_finds_the_marker_from_a_subdirectory(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "a.txt").write_text("a")
    subprocess.run(["git", "add", "a.txt"], cwd=tmp_path, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x"], cwd=tmp_path, check=True)
    (tmp_path / "c.txt").write_text("c")
    subprocess.run(["git", "add", "c.txt"], cwd=tmp_path, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "y"], cwd=tmp_path, check=True)
    rt = tmp_path / ".agent/runtime"
    rt.mkdir(parents=True)
    (rt / "commit-allowlist.json").write_text(json.dumps({"allowed": ["b.txt"]}))
    sub = tmp_path / "docs"
    sub.mkdir()
    event = {"cwd": str(sub), "tool_input": {"command": "git commit -m x"}}
    r = run_hook("commit_audit.py", event, sub)
    assert r.returncode == 2
    assert "c.txt" in r.stderr
