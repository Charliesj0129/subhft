#!/usr/bin/env python3
"""Ratchet: no new `#` comment lines in Python source.

CLAUDE.md forbids `#` annotations in this codebase ("Use lint rule instead"). Files
under src/, research/, scripts/ and .claude/hooks/ may carry no more comment
lines than scripts/comment_baseline.json records for them, and a file with no
baseline entry may carry none. A file may only go down.

Comments are counted from the tokenizer, so a `#` inside a string, f-string or
docstring is not a comment. Not counted: the shebang on line 1, a PEP 263
encoding line, and a comment that opens with a tool directive another gate
already governs (noqa, type: ignore, pragma: no cover, fmt: off, pylint:, mypy:,
nosec, precision-ok, ...); check_suppressions.py and the float gate own those.

Exit 0 pass, 1 findings (or a refused baseline change), 2 usage or environment
error. `--files F...` checks only those files and names the added comment lines
(the editor hook uses it). `--init` writes the first baseline and refuses to
overwrite one. `--update` lowers or drops baseline entries to the current counts
and refuses, writing nothing, if any file would raise or add an entry.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys
import tokenize
from collections.abc import Iterable, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = Path("scripts/comment_baseline.json")
SCAN_DIRS = ("src", "research", "scripts", ".claude/hooks")
SKIP_DIRS = frozenset(
    {
        "__pycache__",
        ".venv",
        "venv",
        "site-packages",
        "node_modules",
        ".git",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
    }
)
SHOW_LIMIT = 20
_DIRECTIVE = re.compile(
    r"#\s*(?:(?i:noqa)(?![\w-])|type:\s*ignore\b|pragma:\s*no\s+(?:cover|branch)\b|fmt:\s*(?:off|on|skip)\b"
    r"|isort:\s*(?:skip|skip_file|off|on|split)\b|(?:pylint|mypy|pyright|ruff|flake8|yapf):|nosec(?![\w-])|precision-ok\b)"
)
_CODING = re.compile(r"^[ \t\f]*#.*?coding[:=][ \t]*[-_.a-zA-Z0-9]+")
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_TOKEN_ERRORS = (tokenize.TokenError, SyntaxError, UnicodeDecodeError, ValueError)

Comments = list[tuple[int, str]]


def comments_of(source: bytes) -> Comments:
    """(line, text) of every countable comment; raises one of _TOKEN_ERRORS on source that does not tokenize."""
    head = [raw.decode("latin-1") for raw in source.splitlines()[:2]]
    found: Comments = []
    for tok in tokenize.tokenize(io.BytesIO(source).readline):
        if tok.type != tokenize.COMMENT:
            continue
        line = tok.start[0]
        if line == 1 and tok.string.startswith("#!"):
            continue
        if line <= 2 and _CODING.match(head[line - 1]):
            continue
        if _DIRECTIVE.match(tok.string):
            continue
        found.append((line, tok.string))
    return found


def python_files(root: Path) -> list[Path]:
    found: list[Path] = []
    for scan in SCAN_DIRS:
        for dirpath, dirnames, filenames in os.walk(root / scan):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            found.extend(Path(dirpath, name) for name in sorted(filenames) if name.endswith(".py"))
    return found


def scan(root: Path, paths: Iterable[Path]) -> tuple[dict[str, Comments], dict[str, str]]:
    """({relative path: its comments} for files that have any, {relative path: why it could not be read})."""
    comments: dict[str, Comments] = {}
    errors: dict[str, str] = {}
    for path in paths:
        rel = path.relative_to(root).as_posix()
        try:
            found = comments_of(path.read_bytes())
        except (OSError, *_TOKEN_ERRORS) as exc:
            errors[rel] = f"{type(exc).__name__}: {exc}"
            continue
        if found:
            comments[rel] = found
    return comments, errors


def selected_files(root: Path, names: Sequence[str]) -> list[Path]:
    """The given files that are Python files under a scanned directory; others are ignored."""
    chosen: list[Path] = []
    for name in names:
        path = Path(name).resolve()
        try:
            rel = path.relative_to(root)
        except ValueError:
            continue
        if (
            path.suffix == ".py"
            and path.is_file()
            and rel.parts
            and any(rel.as_posix().startswith(scan + "/") for scan in SCAN_DIRS)
        ):
            chosen.append(path)
    return chosen


def added_lines(root: Path, rel: str) -> set[int] | None:
    """Lines added or changed against HEAD; None when git cannot say (untracked file, no repository)."""
    try:
        tracked = subprocess.run(
            ["git", "ls-files", "--error-unmatch", "--", rel], cwd=root, capture_output=True, timeout=10
        )
        diff = subprocess.run(
            ["git", "diff", "-U0", "HEAD", "--", rel], cwd=root, capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if tracked.returncode != 0 or diff.returncode != 0:
        return None
    lines: set[int] = set()
    for row in diff.stdout.splitlines():
        hunk = _HUNK.match(row)
        if hunk:
            start = int(hunk.group(1))
            lines.update(range(start, start + int(hunk.group(2) or 1)))
    return lines


def load_baseline(path: Path) -> dict[str, int] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or not all(isinstance(k, str) and type(v) is int and v >= 0 for k, v in raw.items()):
        return None
    return raw


def write_baseline(path: Path, counts: dict[str, int]) -> None:
    path.write_text(json.dumps(counts, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def counts_of(comments: dict[str, Comments]) -> dict[str, int]:
    return {rel: len(found) for rel, found in comments.items()}


def over_baseline(counts: dict[str, int], base: dict[str, int]) -> dict[str, tuple[int, int]]:
    return {rel: (n, base.get(rel, 0)) for rel, n in sorted(counts.items()) if n > base.get(rel, 0)}


def report_over(root: Path, over: dict[str, tuple[int, int]], comments: dict[str, Comments], show: bool) -> None:
    for rel, (n, allowed) in over.items():
        where = f"baseline {allowed}, +{n - allowed}" if allowed else "no baseline entry"
        print(f"{rel}: {n} comment line(s) ({where})")
        if not show:
            continue
        added = added_lines(root, rel)
        shown = [c for c in comments[rel] if added is None or c[0] in added] or comments[rel]
        for line, text in shown[:SHOW_LIMIT]:
            print(f"  {rel}:{line}: {text}")
        if len(shown) > SHOW_LIMIT:
            print(f"  ... and {len(shown) - SHOW_LIMIT} more")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root (default: this checkout)")
    parser.add_argument("--baseline", type=Path, help=f"baseline file (default: <root>/{BASELINE})")
    parser.add_argument(
        "--files", nargs="+", metavar="FILE", help="check only these files and name their added comments"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--init", action="store_true", help="write the first baseline; refuses to overwrite one")
    mode.add_argument("--update", action="store_true", help="lower or drop baseline entries; never raises one")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.files and (args.init or args.update):
        parser.error("--files cannot be combined with --init or --update")
    root = args.root.resolve()
    if not any((root / scan).is_dir() for scan in SCAN_DIRS):
        print(f"comment-ratchet: none of {', '.join(SCAN_DIRS)} under {root}; run from the repo root", file=sys.stderr)
        return 2
    baseline_path = args.baseline or root / BASELINE

    if args.init and baseline_path.exists():
        print(f"comment-ratchet: {baseline_path} exists; --init never overwrites a baseline (use --update)")
        return 1
    base: dict[str, int] = {}
    if not args.init:
        loaded = load_baseline(baseline_path)
        if loaded is None:
            print(
                f"comment-ratchet: baseline {baseline_path} is missing or malformed; --init writes the first one",
                file=sys.stderr,
            )
            return 2
        base = loaded

    paths = selected_files(root, args.files) if args.files else python_files(root)
    comments, errors = scan(root, paths)
    for rel, why in sorted(errors.items()):
        print(f"{rel}: cannot be checked ({why})")
    counts = counts_of(comments)
    over = over_baseline(counts, base)

    if args.init:
        if errors:
            return 1
        write_baseline(baseline_path, counts)
        print(f"comment-ratchet: baseline written ({sum(counts.values())} comment lines in {len(counts)} files)")
        return 0
    if args.update:
        if over or errors:
            report_over(root, over, comments, show=False)
            print("comment-ratchet: refusing --update: it only lowers or drops entries, never raises or adds one")
            return 1
        write_baseline(baseline_path, counts)
        print(f"comment-ratchet: baseline lowered to {sum(counts.values())} comment lines in {len(counts)} files")
        return 0

    report_over(root, over, comments, show=bool(args.files))
    if over:
        print(
            "comment-ratchet: '#' comments are not allowed (CLAUDE.md); say it in a name, a type, a test or a lint rule"
        )
    if over or errors:
        return 1
    print(f"comment-ratchet: ok ({sum(counts.values())} comment lines in {len(counts)} of {len(paths)} files checked)")
    shrunk = sorted(rel for rel, allowed in base.items() if counts.get(rel, 0) < allowed) if not args.files else []
    if shrunk:
        print(f"comment-ratchet: {len(shrunk)} file(s) below baseline; run --update to lock the gain")
    return 0


if __name__ == "__main__":
    sys.exit(main())
