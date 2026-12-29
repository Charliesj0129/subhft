"""Run a pytest command and, when tests fail, say which of them fail the same way without this branch's changes.

The failing tests run a second time in a temporary clone of the merge base with origin/main, so the working tree is
never stashed or touched. A clone without origin/main compares with HEAD. "Same way" means the same reason in pytest's summary; a test that fails there for another
reason (a file git does not track, for example) is not excused.

Usage: python scripts/base_failures.py [--base REF] -- <pytest command>
Exit code: always the command's own. The comparison only adds lines; it never turns a failure into a pass.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Sequence
from pathlib import Path

DEFAULT_BASE = "origin/main"
MAX_TESTS = 60
TIMEOUT_S = 180
SUMMARY = re.compile(r"^(?:FAILED|ERROR) (tests/\S+?\.py(?:::[^\[]*?(?:\[.*?\])?)?)(?: - (.*))?$")


def failures(output: str) -> dict[str, str]:
    """Test id -> reason, from the short summary; a test that failed and whose teardown failed too has both reasons."""
    reasons: dict[str, list[str]] = {}
    for line in output.splitlines():
        if match := SUMMARY.match(line):
            said = reasons.setdefault(match[1], [])
            if match[2] and match[2] not in said:
                said.append(match[2])
    return {test: " | ".join(said) for test, said in reasons.items()}


def _pytest(
    command: Sequence[str], cwd: Path, timeout: float | None = None, **extra: str
) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "COLUMNS": "400", **extra}
    return subprocess.run(
        command, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=timeout
    )


@contextlib.contextmanager
def base_checkout(root: Path, base: str) -> Iterator[Path]:
    """A temporary clone at the merge base with ``base``; the working tree is never touched."""

    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout.strip()

    if base == DEFAULT_BASE and not git("for-each-ref", f"refs/remotes/{base}"):
        base = "HEAD"
    start = git("merge-base", base, "HEAD")
    with tempfile.TemporaryDirectory(prefix="base_failures_") as directory:
        clone = Path(directory) / "base"
        git("clone", "--quiet", "--shared", "--no-checkout", str(root), str(clone))
        git("-C", str(clone), "checkout", "--quiet", "--detach", start)
        yield clone


def on_base(root: Path, base: str, tests: Sequence[str]) -> dict[str, str]:
    """The failures of these tests at the merge base; reasons name files as if they were in this checkout."""
    with base_checkout(root, base) as clone:
        there = [test for test in tests if (clone / test.split("::")[0]).is_file()]
        if not there:
            return {}
        command = [sys.executable, "-m", "pytest", "--no-cov", "-q", "--tb=no", *there]
        done = _pytest(command, clone, TIMEOUT_S, PYTHONPATH=str(clone / "src"))
        return {test: reason.replace(str(clone), str(root)) for test, reason in failures(done.stdout).items()}


def verdicts(here: dict[str, str], base: dict[str, str]) -> list[str]:
    old = [test for test, reason in here.items() if base.get(test) == reason]
    mine = [test for test in here if test not in old]
    lines = [f"FAIL also without your change: {test}" for test in old]
    if old:
        lines += [f"FAIL only with your change: {test}" for test in mine]
    return [*lines, f"FAIL {len(mine)} only with your change, {len(old)} also without it"]


def comparison(output: str) -> set[str] | None:
    """Read back what verdicts() printed: the tests that fail the same way at the base, or None if not compared."""
    if not re.search(r"^FAIL \d+ only with your change, \d+ also without it$", output, re.MULTILINE):
        return None
    return set(re.findall(r"^FAIL also without your change: (.+)$", output, re.MULTILINE))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", default=DEFAULT_BASE)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("no command given")
    root = Path.cwd()
    done = _pytest(command, root)
    print(done.stdout, end="", flush=True)
    here = failures(done.stdout) if done.returncode else {}
    if not here:
        return done.returncode
    if len(here) > MAX_TESTS:
        print(f"FAIL {len(here)} tests; more than {MAX_TESTS} are not compared with the base")
        return done.returncode
    try:
        print("\n".join(verdicts(here, on_base(root, args.base, list(here)))))
    except (OSError, subprocess.SubprocessError) as error:
        print(f"FAIL not compared with {args.base}: {error}")
    return done.returncode


if __name__ == "__main__":
    sys.exit(main())
