#!/usr/bin/env python3
"""Ratchet of ratchets: no PR may raise an entry of a ratchet baseline file.

Each baseline in scripts/ratchet_baselines.toml (suppression_baseline.json, comment_baseline.json, ...) maps a
file to the count of known violations its own gate tolerates. Those gates compare the tree with the baseline, so a
PR that edits the baseline up passes them. This check reads every registered baseline at the base commit and in the
working tree and fails when an entry rises or a key absent at base appears with a nonzero value. Lowering an entry
or removing a key passes.

Also findings: a baseline registered at base that is no longer registered or no longer exists, a baseline that does
not parse, a changed shape, and a baseline file absent at base unless its registry entry says `bootstrap = true`
(honoured only while the file is absent at base, so a stale flag allows nothing).

Base: --base-ref, else the merge-base of HEAD and origin/main. A base that cannot be resolved, or a baseline that is
malformed at base, is exit 2 and never a pass. CI passes the pull request's base branch and needs its history
(actions/checkout fetch-depth: 0).

Exit 0 pass, 1 findings, 2 usage or environment error.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent.parent
REGISTRY = "scripts/ratchet_baselines.toml"
UPSTREAM = "origin/main"
GIT_TIMEOUT_S = 60
REPO_LOCATION_ENV = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_PREFIX",
    }
)
ENTRY_KEYS = frozenset({"path", "shape", "bootstrap"})

Counts = dict[str, int]


class EnvironmentProblem(Exception):
    """The comparison cannot be made, so it must not pass (exit 2)."""


def parse_count_map(raw: bytes) -> Counts | None:
    """A JSON object of file -> non-negative integer, or None when the bytes are anything else."""
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if isinstance(data, dict) and all(isinstance(k, str) and type(v) is int and v >= 0 for k, v in data.items()):
        return data
    return None


SHAPES: dict[str, Callable[[bytes], Counts | None]] = {"count-map": parse_count_map}


@dataclass(frozen=True)
class Entry:
    path: str
    shape: str
    bootstrap: bool


@dataclass
class Report:
    findings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    files: int = 0
    entries: int = 0


def _entry(row: object, where: str) -> Entry:
    if not isinstance(row, dict) or not {"path", "shape"} <= row.keys() <= ENTRY_KEYS:
        raise EnvironmentProblem(
            f"{where}: {REGISTRY}: each [[baseline]] needs path and shape, and only {sorted(ENTRY_KEYS)}"
        )
    path, shape, bootstrap = row["path"], row["shape"], row.get("bootstrap", False)
    posix = PurePosixPath(path) if isinstance(path, str) else None
    if posix is None or not path or posix.is_absolute() or ".." in posix.parts or str(posix) != path:
        raise EnvironmentProblem(
            f"{where}: {REGISTRY}: path {path!r} must be a normalised relative path inside the repo"
        )
    if shape not in SHAPES:
        raise EnvironmentProblem(f"{where}: {REGISTRY}: {path} has unknown shape {shape!r} (known: {sorted(SHAPES)})")
    if type(bootstrap) is not bool:
        raise EnvironmentProblem(f"{where}: {REGISTRY}: {path} bootstrap must be true or false")
    return Entry(path, shape, bootstrap)


def parse_registry(raw: bytes, where: str) -> dict[str, Entry]:
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise EnvironmentProblem(f"{where}: {REGISTRY} does not parse ({exc})") from exc
    rows = data.get("baseline")
    if not isinstance(rows, list) or not rows:
        raise EnvironmentProblem(f"{where}: {REGISTRY} has no [[baseline]] entries")
    entries: dict[str, Entry] = {}
    for row in rows:
        entry = _entry(row, where)
        if entry.path in entries:
            raise EnvironmentProblem(f"{where}: {REGISTRY} registers {entry.path} twice")
        entries[entry.path] = entry
    return entries


def git(root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    env = {k: v for k, v in os.environ.items() if k not in REPO_LOCATION_ENV}
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, env=env, timeout=GIT_TIMEOUT_S, check=False
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise EnvironmentProblem(f"git {args[0]} could not run: {exc}") from exc


def _why(run: subprocess.CompletedProcess[bytes]) -> str:
    lines = run.stderr.decode("utf-8", "replace").strip().splitlines()
    return lines[-1] if lines else "no detail"


def resolve_base(root: Path, ref: str | None) -> tuple[str, str]:
    """(commit sha, how it was named)."""
    if ref is None:
        run = git(root, "merge-base", "HEAD", UPSTREAM)
        if run.returncode != 0 or not run.stdout.strip():
            raise EnvironmentProblem(
                f"no merge-base of HEAD and {UPSTREAM} ({_why(run)}); fetch {UPSTREAM} or pass --base-ref"
            )
        return run.stdout.decode().strip(), f"merge-base of HEAD and {UPSTREAM}"
    if ref.startswith("-"):
        raise EnvironmentProblem(f"--base-ref {ref!r} is not a ref")
    run = git(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    if run.returncode != 0 or not run.stdout.strip():
        raise EnvironmentProblem(f"--base-ref {ref} is not a reachable commit here; fetch it (fetch-depth: 0)")
    return run.stdout.decode().strip(), ref


def read_at(root: Path, sha: str, rel: str) -> bytes | None:
    """The file's bytes at that commit, None when the commit has no such file."""
    listed = git(root, "ls-tree", "-z", "--name-only", sha, "--", rel)
    if listed.returncode != 0:
        raise EnvironmentProblem(f"cannot list {rel} at {sha[:12]} ({_why(listed)})")
    if rel.encode() not in listed.stdout.split(b"\0"):
        return None
    blob = git(root, "cat-file", "blob", f"{sha}:{rel}")
    if blob.returncode != 0:
        raise EnvironmentProblem(f"cannot read {rel} at {sha[:12]} ({_why(blob)})")
    return blob.stdout


def read_working(root: Path, rel: str) -> bytes | None:
    try:
        return (root / rel).read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise EnvironmentProblem(f"cannot read {rel} ({exc})") from exc


def raised(path: str, base: Counts, work: Counts) -> list[str]:
    found: list[str] = []
    for key in sorted(work):
        new, old = work[key], base.get(key)
        if old is None and new > 0:
            found.append(f"{path}: {key}: new entry {new} (absent at base)")
        elif old is not None and new > old:
            found.append(f"{path}: {key}: raised {old} -> {new}")
    return found


def check_baseline(root: Path, sha: str, entry: Entry, report: Report) -> None:
    parse = SHAPES[entry.shape]
    raw = read_working(root, entry.path)
    if raw is None:
        report.findings.append(f"{entry.path}: registered baseline is missing from the working tree")
        return
    work = parse(raw)
    if work is None:
        report.findings.append(f"{entry.path}: does not parse as a {entry.shape}")
        return
    report.files += 1
    report.entries += len(work)
    base_raw = read_at(root, sha, entry.path)
    if base_raw is None:
        if entry.bootstrap:
            report.notes.append(f"{entry.path}: absent at base, accepted as a first baseline (bootstrap = true)")
            return
        report.findings.append(
            f"{entry.path}: absent at base, so every nonzero entry is new (a first baseline needs bootstrap = true in {REGISTRY})"
        )
        base: Counts = {}
    else:
        parsed = parse(base_raw)
        if parsed is None:
            raise EnvironmentProblem(
                f"{entry.path} at base {sha[:12]} does not parse as a {entry.shape}; cannot tell what rose"
            )
        base = parsed
        if entry.bootstrap:
            report.notes.append(f"{entry.path}: bootstrap = true is stale (the file exists at base); remove it")
    report.findings.extend(raised(entry.path, base, work))


def check(root: Path, sha: str) -> Report:
    current_raw = read_working(root, REGISTRY)
    if current_raw is None:
        raise EnvironmentProblem(f"{REGISTRY} is missing; it lists the ratchet baselines this check guards")
    current = parse_registry(current_raw, "working tree")
    base_raw = read_at(root, sha, REGISTRY)
    at_base = parse_registry(base_raw, f"base {sha[:12]}") if base_raw is not None else {}
    report = Report()
    for path in sorted(at_base.keys() - current.keys()):
        report.findings.append(
            f"{path}: registered at base, no longer in {REGISTRY}; deregistering a baseline lifts its limit"
        )
    for path in sorted(at_base.keys() & current.keys()):
        if at_base[path].shape != current[path].shape:
            report.findings.append(f"{path}: shape changed from {at_base[path].shape} to {current[path].shape}")
    for path in sorted(current):
        check_baseline(root, sha, current[path], report)
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root (default: this checkout)")
    parser.add_argument(
        "--base-ref", help=f"commit-ish the baselines must not rise above (default: merge-base of HEAD and {UPSTREAM})"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = args.root.resolve()
    try:
        sha, named = resolve_base(root, args.base_ref)
        report = check(root, sha)
    except EnvironmentProblem as exc:
        print(f"ratchet-baselines: {exc}", file=sys.stderr)
        return 2
    for line in (*report.findings, *report.notes):
        print(line)
    if report.findings:
        print(
            f"ratchet-baselines: {len(report.findings)} finding(s) against {named} ({sha[:12]}); "
            "a baseline only goes down: fix the code, never edit the count up"
        )
        return 1
    print(
        f"ratchet-baselines: ok ({report.files} baseline file(s), {report.entries} entries, none raised against {named} ({sha[:12]}))"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
