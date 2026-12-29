"""Record and verify a snapshot of the agent harness at a git commit.

`record` writes a JSON manifest: the commit, the git-tracked agent instructions, hooks,
settings and gate registry (hashed from the commit, not from the working tree), the CLI
versions, the models named in the tracked settings, and copies of the private local files.
Private copies are stored with secret-looking values replaced by REDACTED.

`verify --worktree PATH --manifest FILE` checks that the worktree is at the recorded commit,
that every tracked file matches its hash, and that the stored private copies still match.
It exits 1 on any mismatch or missing file and 2 on usage or read errors.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = 1
TRACKED_FILES = (
    "AGENTS.md",
    "CLAUDE.md",
    ".claude/settings.json",
    ".claude/context-diet.json",
    "scripts/gates.toml",
)
TRACKED_DIRS = (".claude/hooks",)
TRACKED_SETTINGS_KEYS = ("model", "modelSettings", "effortLevel")
NOT_RECORDED = (
    {"name": "project-CLAUDE.local.md", "reason": "project rule: not opened unless the owner asks"},
    {"name": "user-settings.json", "reason": "owner decision pending; not read in this snapshot"},
)
SECRET_KEY = re.compile(r"(?i)token|secret|passw|credential|api[_-]?key|bearer|auth")
SECRET_VALUE = re.compile(
    r"(?i)token|secret|passw|api[_-]?key|bearer|sk-[A-Za-z0-9]|ghp_|xox[bp]-|AKIA[0-9A-Z]{8}|PRIVATE KEY"
)
SECRET_LINE = re.compile(
    r"sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|xox[bp]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY"
    r"|\b[A-Z0-9_]*(?:SECRET|PASSWORD|PASSWD|TOKEN|API_KEY|PRIVATE_KEY)[A-Z0-9_]*\s*[:=]\s*[\"']?[A-Za-z0-9+/_-]{8,}"
)
KEY_BEGIN = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY")
KEY_END = re.compile(r"-----END [A-Z ]*PRIVATE KEY")


class SnapshotError(RuntimeError):
    """A snapshot input is missing, unreadable, or not what the command expected."""


def sha256_bytes(data: bytes) -> str:
    """Return the hex sha256 of data."""
    return hashlib.sha256(data).hexdigest()


def _git(repo: Path, *args: str) -> bytes:
    """Run git in repo, whatever GIT_* variable or replace ref points elsewhere; raise SnapshotError on failure."""
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    command = ["git", "--no-replace-objects", "-C", str(repo), *args]
    proc = subprocess.run(command, capture_output=True, check=False, env=env)
    if proc.returncode != 0:
        detail = proc.stderr.decode(errors="replace").strip()
        raise SnapshotError(f"git {' '.join(args)} failed: {detail}")
    return proc.stdout


def resolve_commit(repo: Path, rev: str) -> str:
    """Return the full sha of the commit rev names in repo."""
    return _git(repo, "rev-parse", "--verify", f"{rev}^{{commit}}").decode().strip()


def tracked_paths(repo: Path, commit: str) -> list[str]:
    """List the tracked files of the snapshot at commit, in a stable order."""
    hooks = _git(repo, "ls-tree", "-r", "--name-only", commit, "--", *TRACKED_DIRS).decode().splitlines()
    return [*TRACKED_FILES, *sorted(hooks)]


def hash_tracked(repo: Path, commit: str) -> list[dict[str, str]]:
    """Hash each tracked file as it is stored in commit."""
    return [
        {"path": path, "sha256": sha256_bytes(_git(repo, "show", f"{commit}:{path}"))}
        for path in tracked_paths(repo, commit)
    ]


def models_in_use(repo: Path, commit: str) -> dict[str, Any]:
    """Return the model settings named in the tracked settings file at commit."""
    settings = json.loads(_git(repo, "show", f"{commit}:.claude/settings.json"))
    return {key: settings[key] for key in TRACKED_SETTINGS_KEYS if key in settings}


def cli_version(name: str) -> str | None:
    """Return the first line of `name --version`, None when the CLI is not on PATH, or how the call failed."""
    exe = shutil.which(name)
    if exe is None:
        return None
    proc = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=60, check=False)
    if proc.returncode != 0:
        return f"unknown: exit {proc.returncode}"
    lines = (proc.stdout or proc.stderr).strip().splitlines()
    return lines[0] if lines else None


def _redact(value: Any, counter: list[int]) -> Any:
    """Replace secret-looking keys, env blocks and string values; count each replacement."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if key == "env" or SECRET_KEY.search(key):
                counter[0] += 1
                out[key] = "REDACTED"
            else:
                out[key] = _redact(item, counter)
        return out
    if isinstance(value, list):
        return [_redact(item, counter) for item in value]
    if isinstance(value, str) and SECRET_VALUE.search(value):
        counter[0] += 1
        return "REDACTED"
    return value


def _redact_text(text: str, counter: list[int]) -> str:
    """Replace each line that holds a token-shaped string, or is part of a private key, with REDACTED; count them."""
    lines = []
    in_key = False
    for line in text.splitlines(keepends=True):
        in_key = in_key or bool(KEY_BEGIN.search(line))
        hidden = in_key or bool(SECRET_LINE.search(line))
        in_key = in_key and not KEY_END.search(line)
        if hidden:
            counter[0] += 1
            lines.append("REDACTED\n")
        else:
            lines.append(line)
    return "".join(lines)


def write_private(path: Path, data: bytes) -> None:
    """Write data to path with mode 0600, creating the parent directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        os.fchmod(fd, 0o600)
        handle.write(data)


def copy_private(name: str, source: Path, dest_dir: Path | None) -> dict[str, Any]:
    """Record one private file: hash it, and store a redacted copy in dest_dir when given."""
    entry: dict[str, Any] = {"name": name, "source_path": str(source)}
    if not source.is_file():
        entry["status"] = "absent"
        return entry
    raw = source.read_bytes()
    entry["source_sha256"] = sha256_bytes(raw)
    counter = [0]
    if source.suffix == ".json":
        redacted = json.dumps(_redact(json.loads(raw), counter), indent=2, ensure_ascii=False) + "\n"
        data, suffix = redacted.encode(), ".json"
    else:
        data, suffix = _redact_text(raw.decode(errors="replace"), counter).encode(), source.suffix or ".txt"
    entry["redactions"] = counter[0]
    if dest_dir is None:
        entry["status"] = "not_copied"
        return entry
    stored = dest_dir / f"{name}{suffix}"
    write_private(stored, data)
    entry.update(status="stored", stored_path=str(stored), stored_sha256=sha256_bytes(data))
    return entry


def build_manifest(args: argparse.Namespace) -> dict[str, Any]:
    """Collect every part of the snapshot for the commit named in args."""
    repo = Path(args.repo).resolve()
    commit = resolve_commit(repo, args.commit)
    dest = Path(args.private_dir) if args.private_dir else None
    private: list[dict[str, Any]] = []
    if args.local_settings:
        private.append(copy_private("project-local-settings", Path(args.local_settings), dest))
    private.append(copy_private("user-claude-md", Path(args.user_claude_md), dest))
    skills_dir = Path(args.skills_dir)
    skills = sorted(p.name for p in skills_dir.iterdir()) if skills_dir.is_dir() else None
    return {
        "schema": SCHEMA,
        "label": args.label,
        "commit": commit,
        "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tracked": hash_tracked(repo, commit),
        "versions": {"claude": cli_version("claude"), "codex": cli_version("codex")},
        "models": models_in_use(repo, commit),
        "private": {"files": private, "skills": skills, "not_recorded": list(NOT_RECORDED)},
    }


def verify(worktree: Path, manifest: dict[str, Any]) -> list[str]:
    """Return one problem line per mismatch or missing file; an empty list means the snapshot holds."""
    problems: list[str] = []
    if manifest.get("schema") != SCHEMA:
        problems.append(f"unsupported manifest schema: {manifest.get('schema')}")
    try:
        head = _git(worktree, "rev-parse", "HEAD").decode().strip()
    except SnapshotError as exc:
        return [str(exc)]
    if head != manifest["commit"]:
        problems.append(f"HEAD {head} is not the recorded commit {manifest['commit']}")
    for entry in manifest["tracked"]:
        target = worktree / entry["path"]
        if not target.is_file():
            problems.append(f"missing: {entry['path']}")
        elif sha256_bytes(target.read_bytes()) != entry["sha256"]:
            problems.append(f"mismatch: {entry['path']}")
    recorded = {entry["path"] for entry in manifest["tracked"]}
    for folder in TRACKED_DIRS:
        for target in sorted((worktree / folder).rglob("*")):
            path = target.relative_to(worktree)
            if not target.is_dir() and "__pycache__" not in path.parts and str(path) not in recorded:
                problems.append(f"not recorded: {path}")
    for entry in manifest["private"]["files"]:
        if entry.get("status") != "stored":
            continue
        stored = Path(entry["stored_path"])
        if not stored.is_file():
            problems.append(f"missing private copy: {entry['name']}")
        elif sha256_bytes(stored.read_bytes()) != entry["stored_sha256"]:
            problems.append(f"mismatch private copy: {entry['name']}")
    return problems


def _say(message: str, stream: Any = None) -> None:
    """Write one line to stdout, or to stream when given."""
    (stream or sys.stdout).write(message + "\n")


def cmd_record(args: argparse.Namespace) -> int:
    """Write the manifest and print a summary without any private values."""
    manifest = build_manifest(args)
    write_private(Path(args.out), (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode())
    private = manifest["private"]["files"]
    _say(f"recorded {args.label} at {manifest['commit']}: {len(manifest['tracked'])} tracked files")
    for entry in private:
        _say(f"private {entry['name']}: {entry.get('status')} redactions={entry.get('redactions', 0)}")
    _say(f"skills listed: {len(manifest['private']['skills'] or [])}; manifest: {args.out}")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    """Compare a worktree with a manifest and report each problem."""
    manifest = json.loads(Path(args.manifest).read_text())
    problems = verify(Path(args.worktree), manifest)
    if problems:
        for line in problems:
            _say(f"FAIL {line}")
        return 1
    private = manifest["private"]["files"]
    stored = sum(entry.get("status") == "stored" for entry in private)
    _say(f"OK {len(manifest['tracked'])} tracked files and {stored} private copies match {manifest['commit']}")
    for entry in private:
        if entry.get("status") != "stored":
            _say(f"not compared: {entry['name']} ({entry.get('status')} when recorded)")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Parse the record and verify commands and run one of them."""
    home_claude = Path.home() / ".claude"
    parser = argparse.ArgumentParser(description="Record and verify an agent harness snapshot.")
    sub = parser.add_subparsers(dest="command", required=True)
    rec = sub.add_parser("record", help="write a manifest for a commit")
    rec.add_argument("--repo", default=".", help="repository holding the commit")
    rec.add_argument("--commit", required=True, help="commit to record")
    rec.add_argument("--label", default="v0")
    rec.add_argument("--out", required=True, help="manifest file to write (mode 0600)")
    rec.add_argument("--private-dir", help="directory for redacted private copies")
    rec.add_argument("--local-settings", help="project local settings file to copy")
    rec.add_argument("--user-claude-md", default=str(home_claude / "CLAUDE.md"))
    rec.add_argument("--skills-dir", default=str(home_claude / "skills"))
    ver = sub.add_parser("verify", help="check a worktree against a manifest")
    ver.add_argument("--worktree", required=True)
    ver.add_argument("--manifest", required=True)
    args = parser.parse_args(argv)
    try:
        return cmd_record(args) if args.command == "record" else cmd_verify(args)
    except (SnapshotError, OSError, json.JSONDecodeError, KeyError) as exc:
        _say(f"error: {exc}", sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
