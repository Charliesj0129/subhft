"""workspace_gc: a workspace is removed only after its irreplaceable content is archived.

Regression class: "git worktree remove" / "rm -rf" silently drop ignored files,
local-only commits and loose git objects. Each case builds real git repositories
under tmp_path and checks restoration by extracting the archive. Three
independent reviews found ways earlier versions lost data; each finding has a
case here.
"""

from __future__ import annotations

import os
import socket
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
    """origin (bare) with main; a main clone; allowed root; archive root."""
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    (seed / ".gitignore").write_text("outputs/\n.venv/\n.env\n")
    (seed / "a.txt").write_text("base\n")
    (seed / "nb.ipynb").write_text("cell\n")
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


def _run(world, *targets: Path, apply: bool = True, archive: Path | None = None) -> int:
    argv = [str(t) for t in targets] + ["--allowed-root", str(world["root"])]
    argv += ["--archive-root", str(archive or world["archive"]), "--stamp", "T"]
    return gc.main(argv + (["--apply"] if apply else []))


def _clone(world, name: str = "codex-clone") -> Path:
    clone = world["root"] / name
    _git(world["tmp"], "clone", "-q", str(world["origin"]), str(clone))
    return clone


def _commit(repo: Path, msg: str) -> str:
    _git(repo, "commit", "-q", "--allow-empty", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _clone_with_local_work(world) -> Path:
    clone = _clone(world)
    _git(clone, "checkout", "-qb", "feat/x")
    (clone / "b.txt").write_text("local only\n")
    _git(clone, "add", "b.txt")
    _commit(clone, "local-only commit")
    (clone / "outputs").mkdir()
    (clone / "outputs" / "decision.jsonl").write_text('{"evidence": 1}\n')
    (clone / ".venv" / "lib").mkdir(parents=True)
    (clone / ".venv" / "pyvenv.cfg").write_text("home = /usr\n")
    (clone / ".venv" / "lib" / "big.so").write_text("cache")
    (clone / ".env").write_text("SECRET=1\n")
    return clone


def _dest(world) -> Path:
    (dest,) = list(world["archive"].iterdir())
    return dest


def _tar(world) -> dict[str, bytes | None]:
    with tarfile.open(_dest(world) / "files.tar.gz") as tar:
        out: dict[str, bytes | None] = {}
        for m in tar:
            f = tar.extractfile(m) if m.isreg() else None
            out[m.name] = f.read() if f else None
        return out


def _restored(world) -> Path:
    out = world["tmp"] / "restored"
    if not out.exists():
        out.mkdir()
        with tarfile.open(_dest(world) / "files.tar.gz") as tar:
            tar.extractall(out, filter="data")
    return out


def _restorable(world, sha: str) -> bool:
    """The object exists in a restored git dir, or is reachable from a keep ref in the main repo."""
    restored = _restored(world)
    for head in restored.rglob("HEAD"):
        gd = head.parent
        if (gd / "objects").is_dir():
            r = subprocess.run(["git", f"--git-dir={gd}", "cat-file", "-e", sha], capture_output=True)
            if r.returncode == 0:
                return True
    refs = _git(world["main"], "for-each-ref", "--format=%(refname)", "refs/archive").split()
    for ref in refs:
        listing = _git(world["main"], "rev-list", "--objects", ref)
        if sha in listing:
            return True
    return False


def test_apply_removes_clone_after_archiving_local_commit_and_ignored_evidence(world):
    clone = _clone_with_local_work(world)
    local_sha = _git(clone, "rev-parse", "HEAD")

    assert _run(world, clone) == 0

    assert not clone.exists()
    assert _restorable(world, local_sha)
    files = _tar(world)
    assert files["outputs/decision.jsonl"] == b'{"evidence": 1}\n'
    assert files["b.txt"] == b"local only\n"
    assert not any(n.startswith(".venv") for n in files)
    assert ".env" not in files


def test_secret_file_is_recorded_by_path_not_copied(world):
    clone = _clone_with_local_work(world)
    assert _run(world, clone) == 0
    manifest = (_dest(world) / "manifest.json").read_text()
    assert '".env"' in manifest
    assert "SECRET=1" not in manifest


def test_linked_worktree_keeps_branch_raw_edit_and_private_git_dir(world):
    wt = world["root"] / "wt"
    _git(world["main"], "worktree", "add", "-q", "-b", "fix/y", str(wt))
    (wt / "a.txt").write_text("edited, not committed\n")

    assert _run(world, wt) == 0

    assert not wt.exists()
    assert str(wt) not in _git(world["main"], "worktree", "list")
    assert _git(world["main"], "rev-parse", "--verify", "fix/y")
    files = _tar(world)
    assert files["a.txt"] == b"edited, not committed\n"
    assert f"{gc.EXTERNAL_PREFIX}/0/HEAD" in files


def test_plan_mode_writes_and_deletes_nothing(world):
    clone = _clone_with_local_work(world)
    wt = world["root"] / "wt"
    _git(world["main"], "worktree", "add", "-q", "--detach", str(wt))
    assert _run(world, clone, wt, apply=False) == 0
    assert clone.exists()
    assert wt.exists()
    assert list(world["archive"].iterdir()) == []
    assert _git(world["main"], "for-each-ref", "refs/archive") == ""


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
    blob = _git(repo, "rev-parse", ":staged.txt")

    assert _run(world, repo) == 0

    assert _tar(world)["staged.txt"] == b"only copy\n"
    assert _restorable(world, blob)


@pytest.mark.parametrize("setup", ["crlf", "clean_filter", "autocrlf", "skip_worktree"])
def test_working_tree_bytes_survive_git_transformations(world, setup):
    clone = _clone(world)
    raw = b"cell\r\nOUTPUT\r\n"
    if setup == "clean_filter":
        _git(clone, "config", "filter.strip.clean", "sed /OUTPUT/d")
        (clone / ".git" / "info" / "attributes").write_text("*.ipynb filter=strip\n")
    if setup == "autocrlf":
        _git(clone, "config", "core.autocrlf", "true")
    if setup == "skip_worktree":
        _git(clone, "update-index", "--skip-worktree", "nb.ipynb")
    (clone / "nb.ipynb").write_bytes(raw)

    assert _run(world, clone) == 0

    assert _tar(world)["nb.ipynb"] == raw


@pytest.mark.parametrize("kind", ["clone", "linked"])
def test_staged_only_blob_is_restorable(world, kind):
    if kind == "clone":
        repo = _clone(world)
    else:
        repo = world["root"] / "wt"
        _git(world["main"], "worktree", "add", "-q", "--detach", str(repo))
    (repo / "a.txt").write_text("STAGED-ONLY\n")
    _git(repo, "add", "a.txt")
    blob = _git(repo, "rev-parse", ":a.txt")
    (repo / "a.txt").write_text("on disk\n")

    assert _run(world, repo) == 0

    assert _restorable(world, blob)


def test_annotated_tag_object_and_blob_tag_are_restorable(world):
    clone = _clone(world)
    _git(clone, "tag", "-a", "v1", "-m", "annotated")
    tag_obj = _git(clone, "rev-parse", "v1")
    blob = _git(clone, "hash-object", "-w", "--stdin")
    _git(clone, "tag", "blobtag", blob)

    assert _run(world, clone) == 0

    assert _restorable(world, tag_obj)
    assert _restorable(world, blob)


def test_every_stash_and_reflog_only_commit_is_restorable(world):
    clone = _clone(world)
    shas = []
    for text in ("first\n", "second\n"):
        (clone / "a.txt").write_text(text)
        _git(clone, "stash", "-q")
        shas.append(_git(clone, "rev-parse", "refs/stash"))
    shas.append(_commit(clone, "amended away"))
    _git(clone, "reset", "-q", "--hard", "HEAD~1")

    assert _run(world, clone) == 0

    assert all(_restorable(world, sha) for sha in shas)


def test_deinited_submodule_commit_is_restorable(world):
    clone = _clone(world)
    _git(clone, "submodule", "add", "-q", str(world["origin"]), "sm")
    sm_sha = _commit(clone / "sm", "inside submodule")
    _git(clone, "submodule", "deinit", "-q", "-f", "sm")

    assert _run(world, clone) == 0

    assert _restorable(world, sm_sha)


def test_vanished_inner_worktree_head_is_restorable(world):
    clone = _clone(world)
    inner = clone / "inner-wt"
    _git(clone, "worktree", "add", "-q", "--detach", str(inner))
    sha = _commit(inner, "only in inner worktree")
    subprocess.run(["rm", "-rf", str(inner)], check=True)

    assert _run(world, clone) == 0

    assert _restorable(world, sha)


def test_linked_worktree_private_refs_and_reflog_stay_reachable(world):
    wt = world["root"] / "wt"
    _git(world["main"], "worktree", "add", "-q", "--detach", str(wt))
    tree = _git(wt, "rev-parse", "HEAD^{tree}")
    kept = _git(wt, "commit-tree", tree, "-m", "reachable only from a per-worktree ref")
    _git(wt, "update-ref", "--no-create-reflog", "refs/worktree/keep", kept)
    reflog_only = _commit(wt, "reflog only")
    _git(wt, "checkout", "-q", "--detach", "HEAD~1")

    assert _run(world, wt) == 0

    assert _restorable(world, kept)
    assert _restorable(world, reflog_only)


def test_data_dir_shaped_like_a_git_dir_keeps_its_objects_dir(world):
    clone = _clone(world)
    fake = clone / "outputs" / "fakegit"
    (fake / "objects").mkdir(parents=True)
    (fake / "refs").mkdir()
    (fake / "HEAD").write_text("ref: refs/heads/main\n")
    (fake / "objects" / "results.csv").write_text("1,2\n")

    assert _run(world, clone) == 0

    assert _tar(world)["outputs/fakegit/objects/results.csv"] == b"1,2\n"


def test_repo_inside_cache_dir_is_refused(world):
    clone = _clone(world)
    venv = clone / ".venv"
    venv.mkdir()
    (venv / "pyvenv.cfg").write_text("home = /usr\n")
    _git(venv, "init", "-q", "src-pkg")

    assert _run(world, clone) == 1

    assert (venv / "src-pkg").exists()


@pytest.mark.parametrize("where", ["node_modules", "outputs"])
def test_mount_point_anywhere_inside_is_refused(world, monkeypatch, where):
    clone = _clone(world)
    mnt = clone / where / "mnt"
    mnt.mkdir(parents=True)
    real = os.path.ismount
    monkeypatch.setattr(gc.os.path, "ismount", lambda p: Path(p) == mnt or real(p))

    assert _run(world, clone) == 1

    assert mnt.exists()


def test_socket_is_refused(world, monkeypatch):
    clone = _clone(world)
    (clone / "outputs").mkdir()
    s = socket.socket(socket.AF_UNIX)
    try:
        with monkeypatch.context() as patch:
            patch.chdir(clone / "outputs")
            s.bind("s.sock")
        assert _run(world, clone) == 1
    finally:
        s.close()
    assert clone.exists()


def test_venv_without_pyvenv_cfg_is_archived_not_skipped(world):
    clone = _clone(world)
    (clone / ".venv").mkdir()
    (clone / ".venv" / "notes.txt").write_text("hand written\n")

    assert _run(world, clone) == 0

    assert ".venv/notes.txt" in _tar(world)


@pytest.mark.parametrize("signature", [True, False])
def test_cachedir_tag_marks_a_cache_only_with_the_signature(world, signature):
    clone = _clone(world)
    cache = clone / ".runtime" / "p2-uv-cache"
    (cache / "sdists-v9").mkdir(parents=True)
    (cache / "sdists-v9" / ".git").write_text("")
    (cache / "CACHEDIR.TAG").write_bytes(gc._CACHEDIR_SIGNATURE + b"\n" if signature else b"not a tag\n")

    assert _run(world, clone) == (0 if signature else 1)


@pytest.mark.parametrize("change", ["new_file", "re_edit_tracked", "same_size_mtime_restored", "repo_in_cache"])
def test_change_during_archive_refuses_removal(world, monkeypatch, change):
    clone = _clone_with_local_work(world)
    (clone / "a.txt").write_text("first edit\n")
    real = gc.archive_target

    def archive_then_change(plan, dest, stamp):
        out = real(plan, dest, stamp)
        if change == "new_file":
            (clone / "outputs" / "late.jsonl").write_text("late\n")
        elif change == "re_edit_tracked":
            (clone / "a.txt").write_text("second edit, longer\n")
        elif change == "repo_in_cache":
            _git(clone / ".venv", "init", "-q", "late-repo")
        else:
            p = clone / "outputs" / "decision.jsonl"
            st = p.stat()
            p.write_text('{"evidence": 2}\n')
            os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
        return out

    monkeypatch.setattr(gc, "archive_target", archive_then_change)

    assert _run(world, clone) == 1

    assert clone.exists()


def test_linked_commit_during_archive_refuses_removal(world, monkeypatch):
    wt = world["root"] / "wt"
    _git(world["main"], "worktree", "add", "-q", "--detach", str(wt))
    real = gc.archive_target

    def archive_then_commit(plan, dest, stamp):
        out = real(plan, dest, stamp)
        _commit(wt, "late commit")
        return out

    monkeypatch.setattr(gc, "archive_target", archive_then_commit)

    assert _run(world, wt) == 1

    assert wt.exists()


def test_same_path_archived_twice_never_overwrites_keep_ref(world):
    wt = world["root"] / "wt"
    _git(world["main"], "worktree", "add", "-q", "--detach", str(wt))
    first = _commit(wt, "first life")
    assert _run(world, wt) == 0
    _git(world["main"], "worktree", "add", "-q", "--detach", str(wt))
    _commit(wt, "second life")

    assert _run(world, wt, archive=world["tmp"]) == 1

    assert wt.exists()
    assert _restorable(world, first)


def test_separate_git_dir_clone_is_archived_and_removed(world):
    target = world["root"] / "sep"
    target.mkdir()
    work = target / "work"
    _git(world["tmp"], "clone", "-q", "--separate-git-dir", str(target / "gitdir"), str(world["origin"]), str(work))
    local_sha = _commit(work, "local")

    assert _run(world, target) == 0

    assert not target.exists()
    assert _restorable(world, local_sha)


def test_clone_with_worktree_outside_target_is_refused(world):
    clone = _clone(world)
    _git(clone, "worktree", "add", "-q", "--detach", str(world["tmp"] / "outside-wt"))

    assert _run(world, clone) == 1

    assert clone.exists()


def test_locked_worktree_is_refused(world):
    wt = world["root"] / "locked"
    _git(world["main"], "worktree", "add", "-q", "--detach", "--lock", str(wt))

    assert _run(world, wt) == 1

    assert wt.exists()


def test_nested_linked_worktrees_are_both_removed(world):
    outer = world["root"] / "outer"
    _git(world["main"], "worktree", "add", "-q", "--detach", str(outer))
    _git(world["main"], "worktree", "add", "-q", "--detach", str(outer / "inner"))

    assert _run(world, outer) == 0

    assert not outer.exists()
    assert "outer" not in _git(world["main"], "worktree", "list")


def test_merge_in_progress_is_refused(world):
    clone = _clone(world)
    (clone / ".git" / "MERGE_HEAD").write_text(_git(clone, "rev-parse", "HEAD") + "\n")

    assert _run(world, clone) == 1

    assert clone.exists()


def test_symlink_and_hard_links_are_kept(world):
    clone = _clone(world)
    (clone / "outputs").mkdir()
    (clone / "outputs" / "link").symlink_to("../.git/info")
    (clone / "outputs" / "x").write_text("data\n")
    os.link(clone / "outputs" / "x", clone / "outputs" / "y")

    assert _run(world, clone) == 0

    assert {"outputs/link", "outputs/x", "outputs/y"} <= set(_tar(world))


def test_one_failing_target_does_not_stop_the_next(world):
    broken = world["root"] / "broken"
    broken.mkdir()
    (broken / ".git").write_text("not a gitfile\n")
    good = _clone(world, "good")
    Path(os.fsdecode(os.fsencode(good) + b"/non-utf8-\xff.txt")).write_bytes(b"\xff\xfe")

    assert _run(world, broken, good) == 1

    assert broken.exists()
    assert not good.exists()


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


def test_tar_mismatch_refuses_removal(world, monkeypatch):
    clone = _clone_with_local_work(world)
    real_add = tarfile.TarFile.add

    def dropping_add(self, name, arcname=None, recursive=True, **kw):
        if arcname == "outputs/decision.jsonl":
            return None
        return real_add(self, name, arcname=arcname, recursive=recursive, **kw)

    monkeypatch.setattr(tarfile.TarFile, "add", dropping_add)

    assert _run(world, clone) == 1

    assert (clone / "outputs" / "decision.jsonl").exists()


def test_empty_directory_is_archived(world):
    clone = _clone(world)
    (clone / "outputs" / "empty").mkdir(parents=True)

    assert _run(world, clone) == 0

    assert "outputs/empty" in _tar(world)


@pytest.mark.parametrize("shape", ["dir", "file"])
def test_reserved_external_prefix_in_target_is_refused(world, shape):
    wt = world["root"] / "wt"
    _git(world["main"], "worktree", "add", "-q", "--detach", str(wt))
    if shape == "dir":
        (wt / gc.EXTERNAL_PREFIX / "0").mkdir(parents=True)
        (wt / gc.EXTERNAL_PREFIX / "0" / "HEAD").write_text("PRECIOUS\n")
    else:
        (wt / gc.EXTERNAL_PREFIX).write_text("PRECIOUS\n")

    assert _run(world, wt) == 1

    assert wt.exists()


def test_unreadable_directory_refuses_before_anything_is_deleted(world):
    clone = _clone(world)
    locked = clone / "outputs" / "locked"
    locked.mkdir(parents=True)
    (locked / "data.txt").write_text("keep\n")
    locked.chmod(0)
    try:
        assert _run(world, clone) == 1
        assert (clone / "a.txt").exists()
    finally:
        locked.chmod(0o755)
    assert (locked / "data.txt").exists()


def test_failed_archive_removes_the_keep_ref_it_created(world, monkeypatch):
    wt = world["root"] / "wt"
    _git(world["main"], "worktree", "add", "-q", "--detach", str(wt))

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(gc.tarfile, "open", boom)

    assert _run(world, wt) == 1

    assert _git(world["main"], "for-each-ref", "refs/archive") == ""
    assert wt.exists()


@pytest.mark.parametrize(
    ("name", "secret"),
    [(".env", True), (".env.production", True), (".env.example", False), ("env.txt", False)],
)
def test_is_secret_file_matches_env_files_only(name, secret):
    assert gc.is_secret_file(name) is secret
