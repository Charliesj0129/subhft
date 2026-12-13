"""workspace_gc: a workspace is removed only after its irreplaceable content is archived.

Regression class: "git worktree remove" / "rm -rf" silently drop ignored files and
local-only commits. Each case builds real git repositories under tmp_path; the
review-found cases (unborn HEAD, skip-worktree, CRLF, color.ui, stashes, repos in
caches, change during archive, separate git dir, outside worktree, non-UTF-8)
each have a test that fails on the first version of the tool.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import workspace_gc as gc

GIT_ID = ("-c", "user.email=t@t", "-c", "user.name=t", "-c", "protocol.file.allow=always")


def _git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(cwd), *GIT_ID, *args], check=True, capture_output=True)
    return r.stdout.decode(errors="replace").strip()


@pytest.fixture
def world(tmp_path):
    """origin (bare) with main; a main clone used as archive repo; allowed root; archive root."""
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    (seed / ".gitignore").write_text("outputs/\n.venv/\n.env\n")
    (seed / "a.txt").write_text("base\n")
    (seed / "crlf.txt").write_bytes(b"one\r\ntwo\r\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-qm", "base")
    origin = tmp_path / "origin.git"
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(origin))
    main = tmp_path / "main"
    _git(tmp_path, "clone", "-q", str(origin), str(main))
    root = tmp_path / "worktrees"
    root.mkdir()
    archive = tmp_path / "archive"
    archive.mkdir()
    return {"origin": origin, "main": main, "root": root, "archive": archive, "tmp": tmp_path}


def _run(world, *targets: Path, apply: bool = True) -> int:
    argv = [str(t) for t in targets] + [
        "--allowed-root",
        str(world["root"]),
        "--archive-root",
        str(world["archive"]),
        "--archive-git",
        str(world["main"]),
        "--stamp",
        "T",
    ]
    return gc.main(argv + (["--apply"] if apply else []))


def _clone(world, name: str = "codex-clone") -> Path:
    clone = world["root"] / name
    _git(world["tmp"], "clone", "-q", str(world["origin"]), str(clone))
    return clone


def _clone_with_local_work(world) -> Path:
    clone = _clone(world)
    _git(clone, "checkout", "-qb", "feat/x")
    (clone / "b.txt").write_text("local only\n")
    _git(clone, "add", "b.txt")
    _git(clone, "commit", "-qm", "local-only commit")
    (clone / "outputs").mkdir()
    (clone / "outputs" / "decision.jsonl").write_text('{"evidence": 1}\n')
    (clone / ".venv" / "lib").mkdir(parents=True)
    (clone / ".venv" / "pyvenv.cfg").write_text("home = /usr\n")
    (clone / ".venv" / "lib" / "big.so").write_text("cache")
    (clone / ".env").write_text("SECRET=1\n")
    return clone


def _archived_refs(world) -> str:
    return _git(world["main"], "for-each-ref", "--format=%(objectname) %(refname)", "refs/archive")


def _dest(world) -> Path:
    (dest,) = list(world["archive"].iterdir())
    return dest


def _tar_names(world) -> set[str]:
    with tarfile.open(_dest(world) / "untracked.tar.gz") as tar:
        return set(tar.getnames())


def _patch_applies(world, i: int = 0) -> None:
    fresh = world["tmp"] / "fresh"
    _git(world["tmp"], "clone", "-q", str(world["origin"]), str(fresh))
    _git(fresh, "apply", "--check", str(_dest(world) / f"repo{i}.patch"))


def test_apply_removes_clone_after_archiving_local_commit_and_ignored_evidence(world):
    clone = _clone_with_local_work(world)
    local_sha = _git(clone, "rev-parse", "HEAD")

    assert _run(world, clone) == 0

    assert not clone.exists()
    assert local_sha in _archived_refs(world)
    names = _tar_names(world)
    assert "outputs/decision.jsonl" in names
    assert not any(n.startswith(".venv") for n in names)
    assert ".env" not in names


def test_secret_file_is_recorded_by_path_not_copied(world):
    clone = _clone_with_local_work(world)
    assert _run(world, clone) == 0
    manifest = (_dest(world) / "manifest.json").read_text()
    assert '".env"' in manifest
    assert "SECRET=1" not in manifest


def test_linked_worktree_keeps_branch_and_dirty_patch(world):
    wt = world["root"] / "wt"
    _git(world["main"], "worktree", "add", "-q", "-b", "fix/y", str(wt))
    (wt / "a.txt").write_text("edited, not committed\n")

    assert _run(world, wt) == 0

    assert not wt.exists()
    assert str(wt) not in _git(world["main"], "worktree", "list")
    assert _git(world["main"], "rev-parse", "--verify", "fix/y")
    assert "edited, not committed" in (_dest(world) / "repo0.patch").read_text()


def test_plan_mode_writes_and_deletes_nothing(world):
    clone = _clone_with_local_work(world)
    assert _run(world, clone, apply=False) == 0
    assert clone.exists()
    assert list(world["archive"].iterdir()) == []
    assert _archived_refs(world) == ""


@pytest.mark.parametrize("which", ["outside", "root_itself", "symlink"])
def test_target_outside_allowed_root_is_refused_and_untouched(world, which):
    outside = world["tmp"] / "elsewhere"
    outside.mkdir()
    (outside / "keep.txt").write_text("x")
    target = {"outside": outside, "root_itself": world["root"], "symlink": world["root"] / "link"}[which]
    if which == "symlink":
        target.symlink_to(outside)

    assert _run(world, target) == 1

    assert (outside / "keep.txt").exists()
    assert world["root"].exists()


def test_busy_target_is_refused_and_untouched(world):
    clone = _clone_with_local_work(world)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], cwd=clone)
    try:
        assert _run(world, clone) == 1
    finally:
        proc.kill()
        proc.wait()
    assert (clone / "outputs" / "decision.jsonl").exists()


def test_open_file_in_target_is_busy(world):
    clone = _clone(world)
    with (clone / "a.txt").open():
        assert gc.busy_pids(clone.resolve()) == [os.getpid()]


def test_existing_archive_dir_is_never_overwritten(world):
    clone = _clone_with_local_work(world)
    gc._archive_dir(world["archive"], clone.resolve()).mkdir()

    assert _run(world, clone) == 1

    assert (clone / "outputs" / "decision.jsonl").exists()


def test_unborn_head_with_staged_file_is_archived(world):
    repo = world["root"] / "fresh-init"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "staged.txt").write_text("only copy\n")
    _git(repo, "add", "staged.txt")

    assert _run(world, repo) == 0

    assert "staged.txt" in _tar_names(world)


def test_skip_worktree_edit_is_archived(world):
    clone = _clone(world)
    _git(clone, "update-index", "--skip-worktree", "a.txt")
    (clone / "a.txt").write_text("hidden edit\n")

    assert _run(world, clone) == 0

    assert "a.txt" in _tar_names(world)


@pytest.mark.parametrize("config", [None, "color.ui=always"])
def test_patch_is_byte_exact_and_applies(world, config):
    clone = _clone(world)
    if config:
        key, value = config.split("=")
        _git(clone, "config", key, value)
    (clone / "crlf.txt").write_bytes(b"one\r\nCHANGED\r\n")

    assert _run(world, clone) == 0

    _patch_applies(world)


def test_every_stash_entry_is_archived(world):
    clone = _clone(world)
    shas = []
    for text in ("first\n", "second\n"):
        (clone / "a.txt").write_text(text)
        _git(clone, "stash", "-q")
        shas.append(_git(clone, "rev-parse", "refs/stash"))

    assert _run(world, clone) == 0

    refs = _archived_refs(world)
    assert all(sha in refs for sha in shas)


def test_repo_inside_cache_dir_is_refused(world):
    clone = _clone(world)
    venv = clone / ".venv"
    venv.mkdir()
    (venv / "pyvenv.cfg").write_text("home = /usr\n")
    _git(venv, "init", "-q", "src-pkg")

    assert _run(world, clone) == 1

    assert (venv / "src-pkg").exists()


def test_venv_without_pyvenv_cfg_is_archived_not_skipped(world):
    clone = _clone(world)
    (clone / ".venv").mkdir()
    (clone / ".venv" / "notes.txt").write_text("hand written\n")

    assert _run(world, clone) == 0

    assert ".venv/notes.txt" in _tar_names(world)


def test_change_during_archive_refuses_removal(world, monkeypatch):
    clone = _clone_with_local_work(world)
    real = gc.archive_target

    def archive_then_write(plan, dest, archive_git, stamp):
        out = real(plan, dest, archive_git, stamp)
        (clone / "outputs" / "late.jsonl").write_text("written after plan\n")
        return out

    monkeypatch.setattr(gc, "archive_target", archive_then_write)

    assert _run(world, clone) == 1

    assert (clone / "outputs" / "late.jsonl").exists()


def test_separate_git_dir_clone_is_not_treated_as_linked_worktree(world):
    target = world["root"] / "sep"
    target.mkdir()
    work = target / "work"
    _git(world["tmp"], "clone", "-q", "--separate-git-dir", str(target / "gitdir"), str(world["origin"]), str(work))
    _git(work, "commit", "-q", "--allow-empty", "-m", "local")
    local_sha = _git(work, "rev-parse", "HEAD")

    assert _run(world, target) == 0

    assert not target.exists()
    assert local_sha in _archived_refs(world)


def test_clone_with_worktree_outside_target_is_refused(world):
    clone = _clone(world)
    _git(clone, "worktree", "add", "-q", "--detach", str(world["tmp"] / "outside-wt"))

    assert _run(world, clone) == 1

    assert clone.exists()


def test_merge_in_progress_is_refused(world):
    clone = _clone(world)
    (clone / ".git" / "MERGE_HEAD").write_text(_git(clone, "rev-parse", "HEAD") + "\n")

    assert _run(world, clone) == 1

    assert clone.exists()


def test_one_failing_target_does_not_stop_the_next(world):
    broken = world["root"] / "broken"
    broken.mkdir()
    (broken / ".git").write_text("gitdir: /nonexistent\n")
    good = _clone(world, "good")
    Path(os.fsdecode(os.fsencode(good) + b"/non-utf8-\xff.txt")).write_bytes(b"\xff\xfe")
    (good / "crlf.txt").write_bytes(b"\xff\xfe\r\n")

    assert _run(world, broken, good) == 1

    assert broken.exists()
    assert not good.exists()


def test_empty_directory_is_archived(world):
    clone = _clone(world)
    (clone / "outputs" / "empty").mkdir(parents=True)

    assert _run(world, clone) == 0

    assert "outputs/empty" in _tar_names(world)


def test_uv_cache_marker_is_not_a_repository(world):
    clone = _clone(world)
    sdist = clone / ".agent" / "runtime" / "uv-cache" / "sdists-v9"
    sdist.mkdir(parents=True)
    (sdist / ".git").write_text("")

    assert _run(world, clone) == 0


def test_unexpected_error_in_one_target_does_not_stop_the_next(world, monkeypatch):
    first = _clone(world, "first")
    second = _clone(world, "second")
    real = gc.plan_target

    def flaky(target):
        if target.name == "first":
            raise OSError("disk hiccup")
        return real(target)

    monkeypatch.setattr(gc, "plan_target", flaky)

    assert _run(world, first, second) == 1

    assert first.exists()
    assert not second.exists()


def test_archive_ref_mismatch_refuses_removal(world, monkeypatch):
    clone = _clone_with_local_work(world)
    real = gc._out

    def lying(repo, *args):
        out = real(repo, *args)
        if args[:2] == ("rev-parse", "--verify") and args[2].startswith("refs/archive/"):
            return "0" * 40
        return out

    monkeypatch.setattr(gc, "_out", lying)

    assert _run(world, clone) == 1

    assert (clone / "outputs" / "decision.jsonl").exists()


@pytest.mark.parametrize(
    ("name", "secret"),
    [(".env", True), (".env.production", True), (".env.example", False), ("env.txt", False)],
)
def test_is_secret_file_matches_env_files_only(name, secret):
    assert gc.is_secret_file(name) is secret
