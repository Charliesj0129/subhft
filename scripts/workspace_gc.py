"""Archive-then-remove for agent workspaces (worktrees, clones, sandboxes). Fail-closed.

Why: "git worktree remove" and "rm -rf" delete git-ignored files and local-only
commits, and here those are often the only copy of evidence (decision traces,
audit fallbacks, unpushed Codex work). A clean "git status" does not mean nothing
would be lost. This is the one deletion path for workspace directories: a target
goes only after everything that cannot be regenerated is archived and verified.

Per target (any failure leaves the target on disk; the next target still runs):
  1. target: a real directory strictly inside an --allowed-root, not a symlink,
     no process with its cwd or an open file inside it;
  2. every git repository inside it (worktree, clone, submodule, separate
     git dir) is classified; refused when a merge/rebase/bisect is in progress,
     a refs/worktree ref exists, or a clone has worktrees outside the target;
  3. commits: every ref, HEAD and every stash entry is fetched into --archive-git
     under refs/archive/workspace-gc/<stamp>/<target>/<n>/ and each is verified
     there by object id. Reflog-only commits are NOT archived;
  4. tracked changes (staged or not) go into a byte-exact binary patch;
  5. every file not tracked (untracked, ignored, assume-unchanged, skip-worktree,
     or any file of a repo with no commit yet) goes into a tar with empty dirs;
     regenerable caches (a venv with pyvenv.cfg, CACHE_DIR_NAMES) are skipped
     and refused if they hold a nested repository; secret files (.env*) are
     recorded by path, never copied;
  6. the target is planned again after archiving; any change refuses removal;
  7. --apply only: linked worktrees are unregistered (branch refs stay), the
     directory goes.

Without --apply nothing is written or deleted; the plan is printed.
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
_SECRET_SAFE_SUFFIXES = (".example", ".sample", ".template")
_IN_PROGRESS = ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG")
_DIFF = ("-c", "color.ui=never", "diff", "--binary", "--no-color", "--no-ext-diff", "--no-textconv", "HEAD")


class Refused(RuntimeError):
    """A fail-closed refusal: the target is left untouched."""


@dataclass
class RepoRecord:
    path: str
    linked_worktree: bool
    head: str
    git_dir: str = ""
    refs: dict[str, str] = field(default_factory=dict)
    archived_under: str | None = None
    patch: str | None = None


@dataclass
class TargetPlan:
    target: Path
    repos: list[RepoRecord] = field(default_factory=list)
    keep: dict[str, tuple[int, int]] = field(default_factory=dict)
    skipped_secrets: list[str] = field(default_factory=list)
    skipped_cache_dirs: int = 0
    status_digest: str = ""


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, timeout=1800)
    if check and r.returncode != 0:
        err = r.stderr.decode(errors="replace").strip()[:300]
        raise Refused(f"git {' '.join(args)} in {repo} failed: {err}")
    return r


def _out(repo: Path, *args: str) -> str:
    return os.fsdecode(_git(repo, *args).stdout).strip()


def is_secret_file(name: str) -> bool:
    return name == ".env" or (name.startswith(".env.") and not name.endswith(_SECRET_SAFE_SUFFIXES))


def _is_cache_dir(path: Path) -> bool:
    if path.name in _VENV_NAMES:
        return (path / "pyvenv.cfg").is_file()
    return path.name in CACHE_DIR_NAMES


def _is_git_marker(path: Path) -> bool:
    """A real repository marker: a .git dir with HEAD, or a 'gitdir:' file."""
    if path.is_dir():
        return (path / "HEAD").exists()
    try:
        with path.open("rb") as f:
            return f.read(7) == b"gitdir:"
    except OSError:
        return False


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


def _walk(target: Path, plan: TargetPlan) -> tuple[list[Path], list[Path]]:
    """Repos and kept dirs/files candidates; caches are skipped after a nested-repo check."""
    repos: list[Path] = []
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(target):
        here = Path(dirpath)
        if ".git" in dirnames or ".git" in filenames:
            if not _is_git_marker(here / ".git"):
                raise Refused(f"{here / '.git'} is neither a repository nor a cache marker")
            repos.append(here)
        kept = []
        for d in dirnames:
            p = here / d
            if d == ".git":
                continue
            if p.is_symlink():
                files.append(p)
                continue
            if _is_cache_dir(p):
                _refuse_nested_repo(p)
                plan.skipped_cache_dirs += 1
                continue
            kept.append(d)
        dirnames[:] = kept
        if not kept and not [f for f in filenames if f != ".git"] and here != target:
            files.append(here)
        files.extend(here / f for f in filenames if f != ".git")
    return repos, files


def _refuse_nested_repo(cache_dir: Path) -> None:
    for dirpath, dirnames, filenames in os.walk(cache_dir):
        if (".git" in dirnames or ".git" in filenames) and _is_git_marker(Path(dirpath) / ".git"):
            raise Refused(f"cache dir {cache_dir} holds a repository at {dirpath}")


def _repo_record(repo: Path, target: Path) -> RepoRecord:
    git_dir = Path(_out(repo, "rev-parse", "--absolute-git-dir"))
    common = Path(_out(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    linked = git_dir.resolve() != common.resolve()
    for marker in _IN_PROGRESS:
        if (git_dir / marker).exists():
            raise Refused(f"{repo}: {marker} in progress")
    if _out(repo, "for-each-ref", "refs/worktree", "refs/bisect"):
        raise Refused(f"{repo}: has per-worktree or bisect refs")
    head_r = _git(repo, "rev-parse", "--verify", "-q", "HEAD", check=False)
    head = os.fsdecode(head_r.stdout).strip() if head_r.returncode == 0 else ""
    refs: dict[str, str] = {}
    if head:
        refs["HEAD"] = head
    if not linked:
        for line in _out(repo, "for-each-ref", "--format=%(objectname) %(refname)").splitlines():
            sha, ref = line.split(" ", 1)
            refs[ref] = sha
        stash = _git(repo, "log", "-g", "--format=%H", "refs/stash", check=False)
        for i, sha in enumerate(os.fsdecode(stash.stdout).split()):
            refs[f"stash/{i}"] = sha
        for block in _out(repo, "worktree", "list", "--porcelain").split("\n\n")[1:]:
            wt = Path(block.splitlines()[0].removeprefix("worktree ")).resolve()
            if not wt.is_relative_to(target):
                raise Refused(f"{repo} has a worktree outside the target: {wt}")
    return RepoRecord(
        path=str(repo.relative_to(target)) or ".", linked_worktree=linked, head=head, refs=refs, git_dir=str(common)
    )


def _tracked(repo: Path, head: str) -> set[str]:
    """Paths whose committed content is current; anything else must be archived."""
    if not head:
        return set()
    out = set()
    for entry in _git(repo, "ls-files", "-v", "-z").stdout.split(b"\0"):
        if len(entry) > 2 and entry[:1] == b"H":
            out.add(os.fsdecode(entry[2:]))
    return out


def plan_target(target: Path) -> TargetPlan:
    plan = TargetPlan(target=target)
    repos, files = _walk(target, plan)
    tracked: dict[Path, set[str]] = {}
    digest = hashlib.sha256()
    for repo in repos:
        rec = _repo_record(repo, target)
        plan.repos.append(rec)
        tracked[repo] = _tracked(repo, rec.head)
        digest.update(_git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=no").stdout)
        digest.update(json.dumps(rec.refs, sort_keys=True).encode())
    plan.status_digest = digest.hexdigest()
    git_dirs = [Path(r.git_dir).resolve() for r in plan.repos]
    files = [p for p in files if not any(p.resolve().is_relative_to(g) for g in git_dirs if g.is_relative_to(target))]
    by_depth = sorted(repos, key=lambda p: len(p.parts), reverse=True)
    for p in files:
        rel = str(p.relative_to(target))
        if is_secret_file(p.name) and not p.is_dir():
            plan.skipped_secrets.append(rel)
            continue
        owner = next((r for r in by_depth if p.is_relative_to(r)), None)
        if owner is not None and not p.is_dir() and str(p.relative_to(owner)) in tracked[owner]:
            continue
        st = p.lstat()
        plan.keep[rel] = (st.st_size if stat.S_ISREG(st.st_mode) else 0, st.st_mtime_ns)
    return plan


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_.") or "x"


def archive_commits(rec: RepoRecord, repo: Path, archive_git: Path, prefix: str) -> None:
    """Fetch every ref of rec into archive_git under prefix and verify each object id there."""
    if not rec.refs:
        return
    tmp = []
    for name, sha in rec.refs.items():
        if name.startswith("stash/"):
            ref = f"refs/workspace-gc-tmp/{name}"
            _git(repo, "update-ref", ref, sha)
            tmp.append(ref)
    specs = [
        f"+{('refs/workspace-gc-tmp/' + n) if n.startswith('stash/') else n}:{prefix}/{_safe(n)}" for n in rec.refs
    ]
    _git(archive_git, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", str(repo), *specs)
    for ref in tmp:
        _git(repo, "update-ref", "-d", ref)
    for name, sha in rec.refs.items():
        got = _out(archive_git, "rev-parse", "--verify", f"{prefix}/{_safe(name)}")
        if got != sha:
            raise Refused(f"archive ref for {name} is {got}, expected {sha}")
    rec.archived_under = prefix


def archive_target(plan: TargetPlan, dest: Path, archive_git: Path, stamp: str) -> dict:
    """Write commits into archive_git and patch/tar/manifest into dest (must not exist)."""
    if dest.exists():
        raise Refused(f"archive dir {dest} already exists; never overwritten")
    if dest.resolve().is_relative_to(plan.target) or archive_git.resolve().is_relative_to(plan.target):
        raise Refused("archive location is inside the target")
    dest.mkdir(parents=True)
    try:
        return _archive_into(plan, dest, archive_git, stamp)
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise


def _archive_into(plan: TargetPlan, dest: Path, archive_git: Path, stamp: str) -> dict:
    artifacts: dict[str, str] = {}
    base = f"refs/archive/workspace-gc/{stamp}/{_safe(str(plan.target))}"
    for i, rec in enumerate(plan.repos):
        repo = plan.target / rec.path
        archive_commits(rec, repo, archive_git, f"{base}/{i}")
        if rec.head:
            diff = _git(repo, *_DIFF).stdout
            if diff:
                patch = dest / f"repo{i}.patch"
                patch.write_bytes(diff)
                rec.patch = patch.name
                artifacts[patch.name] = _sha256(patch)
    tar_path = dest / "untracked.tar.gz"
    with tarfile.open(tar_path, "w:gz", compresslevel=1) as tar:
        for rel in plan.keep:
            tar.add(plan.target / rel, arcname=rel, recursive=False)
    with tarfile.open(tar_path, "r:gz") as tar:
        got = {m.name: m.size for m in tar}
    want = {rel: size for rel, (size, _) in plan.keep.items()}
    if got != want:
        missing = sorted(set(want) - set(got))[:5]
        raise Refused(f"tar does not match plan (missing or resized: {missing or 'sizes differ'})")
    artifacts[tar_path.name] = _sha256(tar_path)
    manifest = {
        "target": str(plan.target),
        "archive_git": str(archive_git),
        "repos": [asdict(r) for r in plan.repos],
        "untracked_entries": len(plan.keep),
        "skipped_secret_paths": plan.skipped_secrets,
        "skipped_cache_dirs": plan.skipped_cache_dirs,
        "artifacts_sha256": artifacts,
    }
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=2))
    return manifest


def _unchanged_since(plan: TargetPlan) -> None:
    again = plan_target(plan.target)
    if again.keep != plan.keep or again.status_digest != plan.status_digest:
        changed = sorted(set(again.keep) ^ set(plan.keep))[:5]
        raise Refused(f"{plan.target} changed while archiving ({changed or 'content/refs'}); not removed")


def remove_target(plan: TargetPlan) -> None:
    pids = busy_pids(plan.target)
    if pids:
        raise Refused(f"{plan.target} became busy (pids {pids[:10]}); archived but not removed")
    for rec in plan.repos:
        if rec.linked_worktree:
            repo = plan.target / rec.path
            common = _out(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
            r = subprocess.run(
                ["git", "--git-dir", common, "worktree", "remove", "--force", str(repo)],
                capture_output=True,
                timeout=600,
            )
            if r.returncode != 0:
                raise Refused(f"worktree remove {repo}: {r.stderr.decode(errors='replace').strip()[:200]}")
    if plan.target.exists():
        shutil.rmtree(plan.target)


def _archive_dir(archive_root: Path, target: Path) -> Path:
    return archive_root / _safe(str(target))


def process(raw: Path, args: argparse.Namespace) -> str:
    target = validate_target(raw, args.allowed_root)
    plan = plan_target(target)
    summary = (
        f"{target}: repos={len(plan.repos)} refs={sum(len(r.refs) for r in plan.repos)} "
        f"keep={len(plan.keep)} secrets_skipped={len(plan.skipped_secrets)}"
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
    ap.add_argument("--archive-root", type=Path, required=True, help="existing dir for patches, tars, manifests")
    ap.add_argument("--archive-git", type=Path, required=True, help="repository that receives refs/archive/...")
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
