"""List the unit test files that import the changed platform modules, plus the changed test files.

Changed means: different from the merge base with origin/main, committed or not, untracked files included.
On 25 past tasks the import match alone found 89% of the test files that proved the change (median 17 files), so this is
for the inner loop and does not replace the whole suite.

Usage: python scripts/select_tests.py [--base REF] [file.py ...]
Output: one path per line. Exit 0 listed (possibly nothing); 2 usage or git error.
"""

from __future__ import annotations

import argparse
import ast
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

PACKAGE = "hft_platform"
DEFAULT_BASE = "origin/main"


def module_name(path: Path) -> str:
    parts = path.relative_to("src").with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def imported(path: Path) -> set[str]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except SyntaxError:
        return set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith(f"{PACKAGE}."):
            pieces = node.value.split(".")
            names.update(".".join(pieces[:n]) for n in range(2, len(pieces) + 1))
    return {name for name in names if name.startswith(PACKAGE)}


def select(root: Path, changed: Sequence[str]) -> list[str]:
    modules = {
        module_name(Path(name)) for name in changed if name.startswith(f"src/{PACKAGE}/") and name.endswith(".py")
    }
    tests = sorted((root / "tests/unit").rglob("test_*.py"))
    chosen = {str(path.relative_to(root)) for path in tests if imported(path) & modules} if modules else set()
    chosen |= {name for name in changed if name.startswith("tests/unit/") and Path(name).name.startswith("test_")}
    return sorted(name for name in chosen if (root / name).is_file())


def _git(*args: str) -> list[str]:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout.splitlines()


def _names(*args: str) -> list[str]:
    """File names as they are: without -z git puts a name with other than ASCII letters in quotes."""
    done = subprocess.run(["git", *args, "-z"], capture_output=True, text=True, check=True)
    return [name for name in done.stdout.split("\0") if name]


def _exists(ref: str) -> bool:
    return not subprocess.run(["git", "rev-parse", "--verify", "--quiet", ref], capture_output=True).returncode


def changed_files(base: str) -> list[str]:
    """A clone without origin/main has no branch point to compare with, so there only uncommitted changes count."""
    if base == DEFAULT_BASE and not _exists(base):
        print(f"no {base} in this clone: only uncommitted changes are selected", file=sys.stderr)
        base = "HEAD"
    start = _git("merge-base", base, "HEAD")[0]
    return sorted(
        {*_names("diff", "--name-only", "--no-renames", start), *_names("ls-files", "--others", "--exclude-standard")}
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("files", nargs="*", help="changed files; default: ask git")
    parser.add_argument("--base", default=DEFAULT_BASE)
    args = parser.parse_args(argv)
    try:
        files = args.files or changed_files(args.base)
    except subprocess.CalledProcessError as error:
        print(error.stderr.strip(), file=sys.stderr)
        return 2
    print("\n".join(select(Path("."), files)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
