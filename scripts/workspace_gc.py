"""Archive-then-remove for agent workspaces (worktrees, clones, sandboxes). Fail-closed.

Why: "git worktree remove" and "rm -rf" delete git-ignored files and local-only
commits, and here those are often the only copy of evidence (decision traces,
audit fallbacks, unpushed Codex work). This is the one deletion path for
workspace directories: a target goes only after it is archived and verified.

Design rule, learned from three reviews: never decide what is "safe to drop"
from git's point of view. Every selective scheme (tracked vs untracked, refs vs
objects) lost data through some git feature (filters, skip-worktree, staged-only
blobs, tag objects, per-worktree refs, dangling objects). So:
  * files.tar.gz holds EVERY file under the target as raw bytes, git object
    stores included, except regenerable caches (a dir with a CACHEDIR.TAG, a
    venv with pyvenv.cfg, CACHE_DIR_NAMES) and secret files (.env*: path
    recorded, never copied). Restore = extract.
  * a linked worktree whose private git dir lies outside the target: that git
    dir is tarred too (under EXTERNAL_PREFIX), and in its main repository a
    keep commit (tree = the worktree's index, parents = HEAD, its reflog and
    its per-worktree refs) is stored at refs/archive/workspace-gc/<stamp>/
    <path-hash>/<n> with update-ref, never overwritten, so the objects stay
    reachable after "git worktree remove".
  * everything tarred is fingerprinted (size, mtime, ctime, inode) before and
    after archiving, cache dirs are re-checked; any difference refuses removal.
Refused up front: symlink/out-of-root targets, busy targets (cwd or open fd),
mount points or other devices anywhere inside (caches included), repos inside
caches, merges/rebases in progress, locked worktrees, worktrees of an inner
repo that live outside the target, sockets. Without --apply nothing is written
or deleted.
Exit codes: 0 every target done (or planned), 1 a target refused or failed, 2 usage.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

CACHE_DIR_NAMES = frozenset(
    {
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".hypothesis",
        ".import_linter_cache",
        "node_modules",
        "uv-cache",
    }
)
_VENV_NAMES = frozenset({".venv", "venv"})
# https://bford.info/cachedir/ -- uv, pytest and others mark their cache roots with this.
_CACHEDIR_SIGNATURE = b"Signature: 8a477f597d28d172789f06886806bc55"
_SECRET_SAFE_SUFFIXES = (".example", ".sample", ".template")
_IN_PROGRESS = ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG")
_PER_WORKTREE_REFS = ("refs/worktree", "refs/bisect", "refs/rewritten")
EXTERNAL_PREFIX = "__external_gitdir__"


class Refused(RuntimeError):
    """A fail-closed refusal: the target is left untouched."""


@dataclass
class LinkedWorktree:
    worktree: str
    git_dir: str
    common_dir: str
    commits: dict[str, str] = field(default_factory=dict)
    keep_commit: str | None = None
    keep_ref: str | None = None


@dataclass
class TargetPlan:
    target: Path
    dev: int
    linked: list[LinkedWorktree] = field(default_factory=list)
    entries: dict[str, tuple[int, int, int, int]] = field(default_factory=dict)
    sources: dict[str, Path] = field(default_factory=dict)
    skipped_secrets: list[str] = field(default_factory=list)
    skipped_cache_dirs: list[str] = field(default_factory=list)


def _run(args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(args, capture_output=True, stdin=subprocess.DEVNULL, timeout=1800, env=env)


def _git(git_dir: Path, *args: str, check: bool = True, env: dict[str, str] | None = None) -> str:
    r = _run(["git", f"--git-dir={git_dir}", *args], env=env)
    if check and r.returncode != 0:
        err = r.stderr.decode(errors="replace").strip()[:300]
        raise Refused(f"git {' '.join(args)} ({git_dir}) failed: {err}")
    return os.fsdecode(r.stdout).strip()


def is_secret_file(name: str) -> bool:
    return name == ".env" or (name.startswith(".env.") and not name.endswith(_SECRET_SAFE_SUFFIXES))


def _is_cache_dir(path: Path) -> bool:
    try:
        with (path / "CACHEDIR.TAG").open("rb") as f:
            if f.read(len(_CACHEDIR_SIGNATURE)) == _CACHEDIR_SIGNATURE:
                return True
    except OSError:
        pass
    if path.name in _VENV_NAMES:
        return (path / "pyvenv.cfg").is_file()
    return path.name in CACHE_DIR_NAMES


def _is_git_dir(path: Path) -> bool:
    return (path / "HEAD").is_file() and ((path / "objects").is_dir() or (path / "commondir").is_file())


def _gitfile_target(path: Path) -> Path | None:
    try:
        with path.open("rb") as f:
            head = f.read(4096)
    except OSError:
        return None
    if not head.startswith(b"gitdir:"):
        return None
    raw = Path(os.fsdecode(head[7:].strip()))
    return (path.parent / raw).resolve() if not raw.is_absolute() else raw.resolve()


def busy_pids(target: Path, proc: Path = Path("/proc")) -> list[int]:
    """PIDs whose cwd or an open file descriptor is the target or below it."""
    prefix = str(target) + os.sep
    out = []
    for entry in proc.iterdir() if proc.is_dir() else []:
        if not entry.name.isdecimal():
            continue
        links = [entry / "cwd"]
        try:
            links += list((entry / "fd").iterdir())
        except OSError:
            pass
        for link in links:
            try:
                dest = os.readlink(link)
            except OSError:
                continue
            if dest == str(target) or dest.startswith(prefix):
                out.append(int(entry.name))
                break
    return out


def validate_target(raw: Path, allowed_roots: list[Path]) -> Path:
    if raw.is_symlink():
        raise Refused(f"{raw} is a symlink")
    target = raw.resolve()
    if not target.is_dir():
        raise Refused(f"{target} is not an existing directory")
    roots = [r.resolve() for r in allowed_roots]
    if not any(target != r and target.is_relative_to(r) for r in roots):
        raise Refused(f"{target} is not strictly inside an allowed root {[str(r) for r in roots]}")
    pids = busy_pids(target)
    if pids:
        raise Refused(f"{target} is in use by pid(s) {pids[:10]}")
    return target


def _raise(err: OSError) -> None:
    raise Refused(f"cannot read {err.filename}: {err.strerror}")


def _walk(root: Path):
    """os.walk that refuses on an unreadable directory instead of silently skipping it."""
    return os.walk(root, onerror=_raise)


def _check_dir(path: Path, dev: int) -> None:
    if os.path.ismount(path) or path.lstat().st_dev != dev:
        raise Refused(f"{path} is a mount point or another device inside the target")


def _check_cache(cache_dir: Path, dev: int) -> None:
    """A cache is dropped unarchived: it must hold no repository and cross no device."""
    for dirpath, dirnames, filenames in _walk(cache_dir):
        here = Path(dirpath)
        _check_dir(here, dev)
        dirnames[:] = [d for d in dirnames if not (here / d).is_symlink()]
        if _is_git_dir(here) or (".git" in filenames and _gitfile_target(here / ".git")):
            raise Refused(f"cache dir {cache_dir} holds a repository at {here}")
        if ".git" in dirnames and _is_git_dir(here / ".git"):
            raise Refused(f"cache dir {cache_dir} holds a repository at {here}")


def _add(plan: TargetPlan, rel: str, p: Path) -> None:
    st = p.lstat()
    if stat.S_ISSOCK(st.st_mode):
        raise Refused(f"{p} is a socket; it cannot be archived")
    size = st.st_size if stat.S_ISREG(st.st_mode) else 0
    if rel in plan.entries:
        raise Refused(f"two sources map to archive path {rel}")
    plan.entries[rel] = (size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)
    plan.sources[rel] = p


def _scan_tree(plan: TargetPlan, root: Path, prefix: str) -> list[tuple[Path, Path]]:
    """Record every archivable entry under root; return (worktree, git_dir) for each .git gitfile."""
    gitfiles: list[tuple[Path, Path]] = []
    for dirpath, dirnames, filenames in _walk(root):
        here = Path(dirpath)
        _check_dir(here, plan.dev)
        if ".git" in filenames:
            gd = _gitfile_target(here / ".git")
            if gd is None and not _is_cache_dir(here):
                raise Refused(f"{here / '.git'} is neither a repository nor a 'gitdir:' file")
            if gd is not None:
                gitfiles.append((here, gd))
        kept = []
        for d in dirnames:
            p = here / d
            if not p.is_symlink() and _is_cache_dir(p):
                _check_cache(p, plan.dev)
                plan.skipped_cache_dirs.append(prefix + str(p.relative_to(root)))
                continue
            if p.is_symlink():
                _add(plan, prefix + str(p.relative_to(root)), p)
                continue
            kept.append(d)
        dirnames[:] = kept
        if here != root or prefix:
            _add(plan, prefix + (str(here.relative_to(root)) if here != root else "."), here)
        for name in filenames:
            p = here / name
            if is_secret_file(name):
                plan.skipped_secrets.append(prefix + str(p.relative_to(root)))
                continue
            _add(plan, prefix + str(p.relative_to(root)), p)
    return gitfiles


def _check_inner_repo(git_dir: Path, target: Path) -> None:
    for marker in _IN_PROGRESS:
        if (git_dir / marker).exists():
            raise Refused(f"{git_dir}: {marker} in progress")
    if (git_dir / "commondir").is_file():
        return
    out = _git(git_dir, "worktree", "list", "--porcelain")
    for block in out.split("\n\n")[1:]:
        lines = block.splitlines()
        if not lines:
            continue
        wt = Path(lines[0].removeprefix("worktree ")).resolve()
        if any(line.startswith("locked") for line in lines):
            raise Refused(f"{git_dir}: worktree {wt} is locked")
        if not wt.is_relative_to(target):
            raise Refused(f"{git_dir} has a worktree outside the target: {wt}")


def _linked_commits(git_dir: Path) -> dict[str, str]:
    names: dict[str, str] = {}
    head = _git(git_dir, "rev-parse", "--verify", "-q", "HEAD", check=False)
    if head:
        names["HEAD"] = head
    for i, sha in enumerate(_git(git_dir, "log", "-g", "--format=%H", "HEAD", check=False).split()):
        names.setdefault(f"reflog/{i}", sha)
    for line in _git(git_dir, "for-each-ref", "--format=%(objectname) %(refname)", *_PER_WORKTREE_REFS).splitlines():
        sha, ref = line.split(" ", 1)
        names[ref] = sha
    return names


def plan_target(target: Path) -> TargetPlan:
    plan = TargetPlan(target=target, dev=target.lstat().st_dev)
    if os.path.lexists(target / EXTERNAL_PREFIX):
        raise Refused(f"{target / EXTERNAL_PREFIX} exists; that name is reserved for external git dirs")
    gitfiles = _scan_tree(plan, target, "")
    for dirpath, dirnames, _files in _walk(target):
        here = Path(dirpath)
        dirnames[:] = [d for d in dirnames if not (here / d).is_symlink() and not _is_cache_dir(here / d)]
        if _is_git_dir(here):
            _check_inner_repo(here, target)
    for i, (wt, gd) in enumerate(gitfiles):
        if gd.is_relative_to(target):
            continue
        if not (gd / "commondir").is_file():
            raise Refused(f"{wt}: git dir {gd} outside the target is not a linked-worktree git dir")
        for marker in (*_IN_PROGRESS, "locked"):
            if (gd / marker).exists():
                raise Refused(f"{gd}: {marker} present")
        common = (gd / (gd / "commondir").read_text().strip()).resolve()
        rec = LinkedWorktree(worktree=str(wt), git_dir=str(gd), common_dir=str(common), commits=_linked_commits(gd))
        plan.linked.append(rec)
        _scan_tree(plan, gd, f"{EXTERNAL_PREFIX}/{i}/")
    return plan


def _path_key(target: Path) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", target.name).strip("_.") or "x"
    return f"{hashlib.sha256(os.fsencode(target)).hexdigest()[:16]}-{safe}"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def keep_linked(rec: LinkedWorktree, ref: str) -> None:
    """In the main repo: one commit whose tree is the worktree index and whose parents are its commits."""
    common = Path(rec.common_dir)
    if _git(common, "for-each-ref", ref):
        raise Refused(f"{ref} already exists; never overwritten")
    index = Path(rec.git_dir) / "index"
    if index.exists():
        # write-tree rewrites the cache-tree extension of the index it reads; use a copy
        # so the worktree's own index (fingerprinted, inside the archive) stays untouched.
        scratch = Path(_git(common, "rev-parse", "--absolute-git-dir")) / f"workspace-gc-index-{os.getpid()}"
        shutil.copyfile(index, scratch)
        try:
            tree = _git(common, "write-tree", env={**os.environ, "GIT_INDEX_FILE": str(scratch)})
        finally:
            scratch.unlink(missing_ok=True)
    else:
        tree = _git(common, "hash-object", "-t", "tree", "-w", "/dev/null")
    parents = [a for sha in dict.fromkeys(rec.commits.values()) for a in ("-p", sha)]
    ident = ["-c", "user.name=workspace-gc", "-c", "user.email=workspace-gc@localhost"]
    keep = _git(common, *ident, "commit-tree", tree, *parents, "-m", f"workspace-gc keep {rec.worktree}")
    _git(common, "update-ref", ref, keep, "")
    if _git(common, "rev-parse", "--verify", ref) != keep:
        raise Refused(f"{ref} does not point at keep commit {keep}")
    rec.keep_commit, rec.keep_ref = keep, ref


def archive_target(plan: TargetPlan, dest: Path, stamp: str) -> dict:
    if dest.exists():
        raise Refused(f"archive dir {dest} already exists; never overwritten")
    if dest.resolve().is_relative_to(plan.target):
        raise Refused("archive location is inside the target")
    dest.mkdir(parents=True)
    try:
        return _archive_into(plan, dest, stamp)
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        for rec in plan.linked:
            if rec.keep_ref and rec.keep_commit:
                _git(Path(rec.common_dir), "update-ref", "-d", rec.keep_ref, rec.keep_commit, check=False)
                rec.keep_ref = rec.keep_commit = None
        raise


def _archive_into(plan: TargetPlan, dest: Path, stamp: str) -> dict:
    base = f"refs/archive/workspace-gc/{stamp}/{_path_key(plan.target)}"
    for i, rec in enumerate(plan.linked):
        keep_linked(rec, f"{base}/{i}")
    tar_path = dest / "files.tar.gz"
    with tarfile.open(tar_path, "w:gz", compresslevel=1) as tar:
        for rel, src in plan.sources.items():
            tar.add(src, arcname=rel, recursive=False)
    with tarfile.open(tar_path, "r:gz") as tar:
        members = {m.name: m for m in tar}
    if set(members) != set(plan.entries):
        missing = sorted(set(plan.entries) - set(members))[:5]
        raise Refused(f"tar entries differ from plan (missing: {missing})")
    for rel, (size, *_rest) in plan.entries.items():
        m = members[rel]
        if m.isreg() and m.size != size:
            raise Refused(f"tar size of {rel} is {m.size}, planned {size}")
    manifest = {
        "target": str(plan.target),
        "linked_worktrees": [asdict(r) for r in plan.linked],
        "entries": len(plan.entries),
        "skipped_secret_paths": plan.skipped_secrets,
        "skipped_cache_dirs": plan.skipped_cache_dirs,
        "files_tar_sha256": _sha256(tar_path),
        "restore": (
            "tar xzf files.tar.gz -C <dir> restores the tree, repos and object stores; "
            f"{EXTERNAL_PREFIX}/<n> is the private git dir of linked_worktrees[n], whose objects stay "
            "reachable in its common_dir from keep_ref"
        ),
    }
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=2))
    return manifest


def _unchanged_since(plan: TargetPlan) -> None:
    again = plan_target(plan.target)
    if again.entries != plan.entries:
        keys = set(again.entries) | set(plan.entries)
        changed = sorted(k for k in keys if again.entries.get(k) != plan.entries.get(k))
        raise Refused(f"{plan.target} changed while archiving ({changed[:5]}); not removed")
    for old, new in zip(plan.linked, again.linked, strict=True):
        if old.commits != new.commits:
            raise Refused(f"{old.worktree}: commits changed while archiving; not removed")


def _rmtree_same_device(target: Path, dev: int) -> None:
    for dirpath, dirnames, _files in _walk(target):
        here = Path(dirpath)
        _check_dir(here, dev)
        dirnames[:] = [d for d in dirnames if not (here / d).is_symlink()]
    shutil.rmtree(target)


def remove_target(plan: TargetPlan) -> None:
    pids = busy_pids(plan.target)
    if pids:
        raise Refused(f"{plan.target} became busy (pids {pids[:10]}); archived but not removed")
    for rec in sorted(plan.linked, key=lambda r: len(Path(r.worktree).parts), reverse=True):
        r = _run(["git", f"--git-dir={rec.common_dir}", "worktree", "remove", "--force", "--force", rec.worktree])
        if r.returncode != 0 and Path(rec.worktree).exists():
            raise Refused(f"worktree remove {rec.worktree}: {r.stderr.decode(errors='replace').strip()[:200]}")
    if plan.target.exists():
        _rmtree_same_device(plan.target, plan.dev)


def _archive_dir(archive_root: Path, target: Path) -> Path:
    return archive_root / _path_key(target)


def process(raw: Path, args: argparse.Namespace) -> str:
    target = validate_target(raw, args.allowed_root)
    plan = plan_target(target)
    summary = (
        f"{target}: entries={len(plan.entries)} linked_worktrees={len(plan.linked)} "
        f"caches_skipped={len(plan.skipped_cache_dirs)} secrets_skipped={len(plan.skipped_secrets)}"
    )
    if not args.apply:
        return f"PLAN {summary}"
    dest = _archive_dir(args.archive_root, target)
    archive_target(plan, dest, args.stamp)
    _unchanged_since(plan)
    remove_target(plan)
    return f"REMOVED {summary} archive={dest}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("targets", nargs="+", type=Path)
    ap.add_argument("--allowed-root", action="append", type=Path, required=True)
    ap.add_argument("--archive-root", type=Path, required=True, help="existing dir for tars and manifests")
    ap.add_argument("--stamp", default=datetime.now(timezone.utc).strftime("%Y%m%d"))
    ap.add_argument("--apply", action="store_true", help="archive, verify, then remove (default: plan only)")
    args = ap.parse_args(argv)
    if args.apply and not args.archive_root.is_dir():
        sys.stderr.write("--archive-root must be an existing directory\n")
        return 2
    failed = 0
    for raw in args.targets:
        try:
            sys.stdout.write(process(raw, args) + "\n")
        except Refused as exc:
            failed += 1
            sys.stderr.write(f"REFUSED {raw}: {exc}\n")
        except Exception as exc:
            failed += 1
            sys.stderr.write(f"REFUSED {raw}: unexpected {type(exc).__name__}: {exc}\n")
        sys.stdout.flush()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
