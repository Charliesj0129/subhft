"""Archive-then-remove for agent workspaces (worktrees, clones, sandboxes). Fail-closed.

Why: "git worktree remove" and "rm -rf" delete git-ignored files and local-only
commits, and here those are often the only copy of evidence (decision traces,
audit fallbacks, unpushed Codex work). This is the one deletion path for
workspace directories: a target goes only after it is archived and verified.

Design: do not decide what is "safe to drop" from git's view of the tree --
filters, autocrlf, skip-worktree, staged-vs-worktree states and deinit-ed
submodules all made that guess lose data. Instead:
  * files: one tar of EVERY file under the target, raw bytes, tracked or not,
    including git-dir metadata (config, index, reflogs, hooks), except
    git object stores (objects/), regenerable caches (CACHE_DIR_NAMES, a venv
    with pyvenv.cfg, any dir with a CACHEDIR.TAG) and secret files (.env*: path recorded, never copied);
  * commits: every ref, reflog entry, worktree HEAD and submodule git dir
    commit is wrapped as parent of one "keep" commit, fetched into
    --archive-git at refs/archive/workspace-gc/<stamp>/<path-hash>/<n>
    (never overwritten), and each commit is checked present there;
  * the target is fingerprinted (size, mtime, ctime, inode per entry) before
    and after archiving; any difference refuses removal.
Refused up front: symlink/out-of-root targets, busy targets (cwd or open fd),
mount points inside, repos inside caches, merges/rebases in progress, locked
worktrees, worktrees outside the target, shallow repos, an --archive-git with
alternates. Removal: linked worktrees deepest-first via "git worktree remove",
then the directory. Without --apply nothing is written or deleted.
Restore: check out refs (manifest lists every sha by name), extract the tar over it.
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
_UPLOAD_ANY_SHA = "--upload-pack=git -c uploadpack.allowAnySHA1InWant=true upload-pack"


class Refused(RuntimeError):
    """A fail-closed refusal: the target is left untouched."""


@dataclass
class RepoRecord:
    git_dir: str
    worktree: str | None
    linked_worktree: bool
    commits: dict[str, str] = field(default_factory=dict)
    keep_commit: str | None = None
    archive_ref: str | None = None


@dataclass
class TargetPlan:
    target: Path
    repos: list[RepoRecord] = field(default_factory=list)
    entries: dict[str, tuple[int, int, int, int]] = field(default_factory=dict)
    skipped_secrets: list[str] = field(default_factory=list)
    skipped_cache_dirs: int = 0


def _run(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(args, cwd=cwd, capture_output=True, stdin=subprocess.DEVNULL, timeout=1800)


def _git(git_dir: Path, *args: str, check: bool = True) -> str:
    return _git_cmd(["git", f"--git-dir={git_dir}", *args], str(git_dir), check)


def _ag(repo: Path, *args: str, check: bool = True) -> str:
    """git in the archive repository (a work tree path, so a linked worktree works too)."""
    return _git_cmd(["git", "-C", str(repo), *args], str(repo), check)


def _git_cmd(cmd: list[str], where: str, check: bool) -> str:
    args = cmd[2:]
    git_dir = where
    r = _run(cmd)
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
    """A git directory (bare, .git, modules/x, worktrees/x): HEAD plus objects or commondir."""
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
        if not entry.name.isdigit():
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


def _refuse_repo_in_cache(cache_dir: Path) -> None:
    for dirpath, dirnames, filenames in os.walk(cache_dir):
        here = Path(dirpath)
        if _is_git_dir(here) or (".git" in filenames and _gitfile_target(here / ".git")):
            raise Refused(f"cache dir {cache_dir} holds a repository at {here}")
        if ".git" in dirnames and _is_git_dir(here / ".git"):
            raise Refused(f"cache dir {cache_dir} holds a repository at {here}")


def _scan(plan: TargetPlan) -> tuple[list[Path], list[tuple[Path, Path]]]:
    """Fill plan.entries; return git dirs and (worktree, git_dir) pairs found under the target."""
    target = plan.target
    git_dirs: list[Path] = []
    worktrees: list[tuple[Path, Path]] = []
    for dirpath, dirnames, filenames in os.walk(target):
        here = Path(dirpath)
        if here != target and os.path.ismount(here):
            raise Refused(f"{here} is a mount point inside the target")
        if _is_git_dir(here):
            git_dirs.append(here)
            if "objects" in dirnames:
                dirnames.remove("objects")
        gitfile = here / ".git"
        if ".git" in filenames:
            gd = _gitfile_target(gitfile)
            if gd is None:
                raise Refused(f"{gitfile} is neither a repository nor a 'gitdir:' file")
            worktrees.append((here, gd))
        elif ".git" in dirnames:
            worktrees.append((here, (here / ".git").resolve()))
        kept = []
        for d in dirnames:
            p = here / d
            if not p.is_symlink() and _is_cache_dir(p):
                _refuse_repo_in_cache(p)
                plan.skipped_cache_dirs += 1
                continue
            if p.is_symlink():
                _add(plan, p)
                continue
            kept.append(d)
        dirnames[:] = kept
        if here != target:
            _add(plan, here)
        for name in filenames:
            p = here / name
            if is_secret_file(name):
                plan.skipped_secrets.append(str(p.relative_to(target)))
                continue
            _add(plan, p)
    return git_dirs, worktrees


def _add(plan: TargetPlan, p: Path) -> None:
    st = p.lstat()
    size = st.st_size if stat.S_ISREG(st.st_mode) else 0
    plan.entries[str(p.relative_to(plan.target))] = (size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)


def _commits(git_dir: Path, linked: bool) -> dict[str, str]:
    """name -> commit sha for everything this git dir can reach a commit from."""
    names: dict[str, str] = {}
    head = _git(git_dir, "rev-parse", "--verify", "-q", "HEAD", check=False)
    if head:
        names["HEAD"] = head
    reflog_scope = ["HEAD"] if linked else ["--all", "HEAD"]
    for i, sha in enumerate(_git(git_dir, "log", "-g", "--format=%H", *reflog_scope, check=False).split()):
        names.setdefault(f"reflog/{i}", sha)
    if not linked:
        for line in _git(git_dir, "for-each-ref", "--format=%(objectname) %(refname)").splitlines():
            sha, ref = line.split(" ", 1)
            names[ref] = sha
        for line in _git(git_dir, "worktree", "list", "--porcelain").splitlines():
            if line.startswith("HEAD "):
                names[f"worktree-head/{len(names)}"] = line[5:]
    peeled: dict[str, str] = {}
    for name, sha in names.items():
        c = _git(git_dir, "rev-parse", "--verify", "-q", f"{sha}^{{commit}}", check=False)
        if c:
            peeled[name] = c
    return peeled


def _check_repo(git_dir: Path, target: Path, linked: bool) -> None:
    for marker in _IN_PROGRESS:
        if (git_dir / marker).exists():
            raise Refused(f"{git_dir}: {marker} in progress")
    if (git_dir / "shallow").exists():
        raise Refused(f"{git_dir}: shallow repository")
    if linked:
        if (git_dir / "locked").exists():
            raise Refused(f"{git_dir}: locked worktree")
        return
    blocks = _git(git_dir, "worktree", "list", "--porcelain").split("\n\n")
    for block in blocks[1:]:
        lines = block.splitlines()
        if not lines:
            continue
        wt = Path(lines[0].removeprefix("worktree ")).resolve()
        if any(line.startswith("locked") for line in lines):
            raise Refused(f"{git_dir}: worktree {wt} is locked")
        if not wt.is_relative_to(target):
            raise Refused(f"{git_dir} has a worktree outside the target: {wt}")


def plan_target(target: Path) -> TargetPlan:
    plan = TargetPlan(target=target)
    git_dirs, worktrees = _scan(plan)
    seen: set[Path] = set()
    for gd in git_dirs:
        if gd.parent.name == "worktrees" and (gd / "commondir").is_file():
            continue
        _check_repo(gd, target, linked=False)
        plan.repos.append(
            RepoRecord(git_dir=str(gd), worktree=None, linked_worktree=False, commits=_commits(gd, False))
        )
        seen.add(gd.resolve())
    for wt, gd in worktrees:
        gd = gd.resolve()
        if gd in seen:
            continue
        if not gd.is_dir():
            raise Refused(f"{wt}: git dir {gd} does not exist")
        linked = (gd / "commondir").is_file()
        _check_repo(gd, target, linked=linked)
        plan.repos.append(
            RepoRecord(git_dir=str(gd), worktree=str(wt), linked_worktree=linked, commits=_commits(gd, linked))
        )
        seen.add(gd)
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


def _refuse_alternates(archive_git: Path) -> None:
    common = Path(_ag(archive_git, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    if (common / "objects" / "info" / "alternates").exists():
        raise Refused(f"--archive-git {archive_git} uses alternates; refusing to rely on borrowed objects")


def archive_commits(rec: RepoRecord, archive_git: Path, ref: str) -> None:
    """Wrap every commit as a parent of one keep commit, fetch it into archive_git, verify each."""
    if not rec.commits:
        return
    src = Path(rec.git_dir)
    if _ag(archive_git, "for-each-ref", ref):
        raise Refused(f"{ref} already exists in the archive; never overwritten")
    tree = _git(src, "hash-object", "-t", "tree", "-w", "--stdin", check=True)
    parents = [a for sha in dict.fromkeys(rec.commits.values()) for a in ("-p", sha)]
    env_id = ["-c", "user.name=workspace-gc", "-c", "user.email=workspace-gc@localhost"]
    keep = _git(src, *env_id, "commit-tree", tree, *parents, "-m", f"workspace-gc keep {rec.git_dir}")
    r = _run(
        [
            "git",
            "-C",
            str(archive_git),
            "fetch",
            "--quiet",
            "--no-tags",
            "--no-write-fetch-head",
            _UPLOAD_ANY_SHA,
            str(src),
            f"{keep}:{ref}",
        ]
    )
    if r.returncode != 0:
        raise Refused(f"fetch into archive failed: {r.stderr.decode(errors='replace').strip()[:300]}")
    if _ag(archive_git, "rev-parse", "--verify", ref) != keep:
        raise Refused(f"archive ref {ref} does not point at keep commit {keep}")
    for name, sha in rec.commits.items():
        if _ag(archive_git, "cat-file", "-t", sha, check=False) != "commit":
            raise Refused(f"commit {sha} ({name}) missing from the archive")
    rec.keep_commit, rec.archive_ref = keep, ref


def archive_target(plan: TargetPlan, dest: Path, archive_git: Path, stamp: str) -> dict:
    if dest.exists():
        raise Refused(f"archive dir {dest} already exists; never overwritten")
    if dest.resolve().is_relative_to(plan.target) or archive_git.resolve().is_relative_to(plan.target):
        raise Refused("archive location is inside the target")
    _refuse_alternates(archive_git)
    dest.mkdir(parents=True)
    try:
        return _archive_into(plan, dest, archive_git, stamp)
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise


def _archive_into(plan: TargetPlan, dest: Path, archive_git: Path, stamp: str) -> dict:
    base = f"refs/archive/workspace-gc/{stamp}/{_path_key(plan.target)}"
    for i, rec in enumerate(plan.repos):
        archive_commits(rec, archive_git, f"{base}/{i}")
    tar_path = dest / "files.tar.gz"
    with tarfile.open(tar_path, "w:gz", compresslevel=1) as tar:
        for rel in plan.entries:
            tar.add(plan.target / rel, arcname=rel, recursive=False)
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
        "archive_git": str(archive_git),
        "repos": [asdict(r) for r in plan.repos],
        "entries": len(plan.entries),
        "skipped_secret_paths": plan.skipped_secrets,
        "skipped_cache_dirs": plan.skipped_cache_dirs,
        "files_tar_sha256": _sha256(tar_path),
        "restore": "git checkout <sha from repos[].commits> in a fresh worktree, then tar xzf files.tar.gz over it",
    }
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=2))
    return manifest


def _unchanged_since(plan: TargetPlan) -> None:
    again = TargetPlan(target=plan.target)
    _scan(again)
    if again.entries != plan.entries:
        changed = sorted(
            k for k in set(again.entries) | set(plan.entries) if again.entries.get(k) != plan.entries.get(k)
        )
        raise Refused(f"{plan.target} changed while archiving ({changed[:5]}); not removed")


def remove_target(plan: TargetPlan) -> None:
    pids = busy_pids(plan.target)
    if pids:
        raise Refused(f"{plan.target} became busy (pids {pids[:10]}); archived but not removed")
    linked = [r for r in plan.repos if r.linked_worktree and r.worktree]
    for rec in sorted(linked, key=lambda r: len(Path(r.worktree or "").parts), reverse=True):
        common = Path(rec.git_dir) / Path((Path(rec.git_dir) / "commondir").read_text().strip())
        r = _run(
            ["git", f"--git-dir={common.resolve()}", "worktree", "remove", "--force", "--force", str(rec.worktree)]
        )
        if r.returncode != 0:
            raise Refused(f"worktree remove {rec.worktree}: {r.stderr.decode(errors='replace').strip()[:200]}")
    if plan.target.exists():
        shutil.rmtree(plan.target)


def _archive_dir(archive_root: Path, target: Path) -> Path:
    return archive_root / _path_key(target)


def process(raw: Path, args: argparse.Namespace) -> str:
    target = validate_target(raw, args.allowed_root)
    plan = plan_target(target)
    summary = (
        f"{target}: repos={len(plan.repos)} commits={sum(len(set(r.commits.values())) for r in plan.repos)} "
        f"entries={len(plan.entries)} secrets_skipped={len(plan.skipped_secrets)}"
    )
    if not args.apply:
        return f"PLAN {summary}"
    dest = _archive_dir(args.archive_root, target)
    archive_target(plan, dest, args.archive_git, args.stamp)
    _unchanged_since(plan)
    remove_target(plan)
    return f"REMOVED {summary} archive={dest}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("targets", nargs="+", type=Path)
    ap.add_argument("--allowed-root", action="append", type=Path, required=True)
    ap.add_argument("--archive-root", type=Path, required=True, help="existing dir for tars and manifests")
    ap.add_argument(
        "--archive-git", type=Path, required=True, help="non-bare repository that receives refs/archive/..."
    )
    ap.add_argument("--stamp", default=datetime.now(timezone.utc).strftime("%Y%m%d"))
    ap.add_argument("--apply", action="store_true", help="archive, verify, then remove (default: plan only)")
    args = ap.parse_args(argv)
    if args.apply and not (args.archive_root.is_dir() and (args.archive_git / ".git").exists()):
        sys.stderr.write("--archive-root must be an existing dir and --archive-git a non-bare repository\n")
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
