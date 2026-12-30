"""Run the checks related to a change and sort every red (task T08 of docs/agent-harness).

Tests run through ``make test-changed``, so selection is scripts/select_tests.py and the comparison with the
branch point is scripts/base_failures.py. Static checks run on the working tree and, when red, again at the
branch point. Every red gets one class and the output line the class rests on:

product           passes at the branch point, and linked to a changed file that is neither a test nor a document
test              passes at the branch point, and only tests changed (or the finding is in a changed test file)
environment       timeout, killed process, missing tool, full disk or unreachable resource
main-already-red  fails the same way at the branch point
unsorted          none of the above can be shown

docs/agent-harness/check.md gives the rules in full.

Usage: harness_check.py                      check the change since the merge base with origin/main
       harness_check.py --log FILE --changed FILE [--tree DIR] [--base-log FILE | --base-green]
                                             sort a saved log, such as ``gh run view --log-failed``
Exit 0 green; 1 red; 2 usage or git error; 3 unverified (nothing was compared, so it is not green).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import base_failures, check_discipline, harness_level, select_tests  # noqa: E402 - needs ROOT on sys.path

PRODUCT = "product"
TEST = "test"
ENVIRONMENT = "environment"
MAIN_RED = "main-already-red"
UNSORTED = "unsorted"
GREEN, RED, UNVERIFIED = "green", "red", "unverified"
EXIT = {GREEN: 0, RED: 1, UNVERIFIED: 3}
REPORT = Path(".runtime/harness-check/last.json")
TIMEOUT_S = 1800
NO_SELECTION = "no unit test imports the changed files"
DEPENDENCY_FILES = re.compile(r"^(pyproject\.toml|uv\.lock|requirements/|docker/build/requirements)")

STEP_ENVIRONMENT = re.compile(
    r"Failed: Timeout \(>|TimeoutExpired|exceeded the maximum execution time|The operation was canceled|timed out after"
    r"|^Killed\b|exit code (?:124|127|137|143)\b|\*\*\* .*Error (?:124|127|137|143)\b|node down: Not properly terminated"
    r"|worker '\w+' crashed|command not found|No module named '(?!hft_platform|scripts|tests|research)"
    r"|No space left on device|Connection refused|Could not resolve host|Temporary failure in name resolution"
    r"|Network is unreachable|Failed to (?:download|fetch)|Cannot connect to the Docker daemon"
)
TEST_ENVIRONMENT = re.compile(
    r"^(?:Failed: Timeout \(>|(?:[\w.]*\.)?(?:ConnectionRefusedError|ConnectionError|TimeoutExpired|MemoryError)\b"
    r"|OSError: \[Errno (?:28|101|111)\]|(?:ModuleNotFoundError: )?No module named '(?!hft_platform|scripts|tests|research)"
    r"|ModuleNotFoundError: No module named '(?!hft_platform|scripts|tests|research))"
    r"|node down: Not properly terminated|worker '\w+' crashed"
)
DISCIPLINE = re.compile(r"^(?:CRITICAL|HIGH|MEDIUM|WARNING): \[(HFT-\w+)\] (\S+?):\d+ ")
FINDINGS = (
    re.compile(r"^Would reformat: (\S+)"),
    re.compile(r"^([\w./-]+\.py): \d+ comment line"),
    re.compile(r"^([\w./-]+\.\w+):\d+(?::\d+)?: (?:error: |[A-Z]+\d+ |invalid-syntax\b)"),
    re.compile(r"^error: Failed to (?:parse|format) ([\w./-]+\.\w+)"),
)
PATHLESS = (
    re.compile(r"^[\w.-]+ +\d[\w.]* +(?:CVE|GHSA|PYSEC)-\S+"),
    re.compile(r"^\[Darwin Gate\] FAILED"),
)
RESOLUTION = re.compile(r"^error: No solution found when resolving dependencies")


@dataclass
class Red:
    check: str
    id: str
    cls: str
    evidence: str
    note: str = ""

    def as_json(self) -> dict[str, str]:
        row = asdict(self)
        row["class"] = row.pop("cls")
        return row


@dataclass
class Base:
    """What the branch point shows; ``compared`` False means nothing was run there."""

    compared: bool = False
    tests: set[str] = field(default_factory=set)
    findings: Counter[str] = field(default_factory=Counter)


@dataclass
class Change:
    files: Sequence[str]
    related: Callable[[str], bool] = lambda test: False

    @property
    def product(self) -> list[str]:
        return [f for f in self.files if not f.startswith(("tests/", "docs/")) and not f.endswith(".md")]

    @property
    def tests(self) -> list[str]:
        return [f for f in self.files if f.startswith("tests/")]


def related_by_import(root: Path, files: Sequence[str]) -> Callable[[str], bool]:
    """True for a test that select_tests picks because it imports a changed module, not because it changed."""
    chosen = set(select_tests.select(root, [f for f in files if not f.startswith("tests/")]))
    return lambda test: test.split("::")[0] in chosen


def signature(test: str, reason: str) -> str:
    """A failure as two logs can be compared: memory addresses differ between runs of the same failure."""
    return f"{test} - {re.sub(r'0x[0-9a-f]+', '0x', reason)}"


def sort_test(test: str, reason: str, change: Change, base: Base) -> Red:
    evidence = f"FAILED {test} - {reason}" if reason else f"FAILED {test}"

    def red(cls: str, note: str = "") -> Red:
        return Red("tests", test, cls, evidence, note)

    if test in base.tests or signature(test, reason) in base.tests:
        return red(MAIN_RED)
    if TEST_ENVIRONMENT.search(reason):
        return red(ENVIRONMENT)
    if not base.compared:
        return red(UNSORTED, "not compared with the branch point")
    path = test.split("::")[0]
    linked = change.related(test) or any(name in reason for name in change.product)
    if linked and path not in change.files:
        return red(PRODUCT, "not rerun, so a flaky test is not ruled out")
    if change.tests and not change.product:
        return red(TEST)
    if linked:
        return red(UNSORTED, "both the test and the code it imports changed")
    return red(UNSORTED, "no import or output line links this test to a changed file")


def findings(output: str) -> list[tuple[str, str]]:
    """(changed-file candidate or "", line) for every line of a static check that states a blocking finding."""
    lines = output.splitlines()
    marked = any("[BLOCKING]" in line for line in lines)
    found = []
    for line in lines:
        discipline = DISCIPLINE.match(line)
        if discipline:
            blocking = "[BLOCKING]" in line if marked else discipline[1] in check_discipline._BLOCKING_RULES
            if blocking:
                found.append((discipline[2], line))
            continue
        match = next((m for pattern in FINDINGS if (m := pattern.match(line))), None)
        if match:
            found.append((match[1], line))
        elif any(pattern.match(line) for pattern in PATHLESS):
            found.append(("", line))
    return found


def finding_key(line: str) -> str:
    """The finding without line numbers, so that code moving does not make an old finding new."""
    return re.sub(r":\d+(?::\d+)?(?=[: ])", "", line.replace("[BLOCKING]", "")).strip()


def sort_findings(check: str, found: Sequence[tuple[str, str]], change: Change, base: Base) -> list[Red]:
    old = Counter(base.findings)
    reds = []
    for path, line in found:
        key = finding_key(line)
        cls, note = UNSORTED, ""
        if old[key]:
            old[key] -= 1
            cls = MAIN_RED
        elif not base.compared:
            note = "not compared with the branch point"
        elif path in change.tests:
            cls = TEST
        elif path in change.product:
            cls = PRODUCT
        else:
            note = "the finding names no changed file"
        reds.append(Red(check, path or key, cls, line.strip(), note))
    return reds


def sort_output(check: str, output: str, code: int, change: Change, base: Base) -> list[Red]:
    """Every red of one check; a failed check in which no rule finds anything is one unsorted red."""
    failed = base_failures.failures(output)
    if failed:
        reds = [sort_test(test, reason, change, base) for test, reason in failed.items()]
        return reds + sort_findings(check, findings(output), change, base)
    if code == 0:
        return []
    lines = output.splitlines()
    resolution = next((line for line in lines if RESOLUTION.match(line)), None)
    if resolution:
        if any(DEPENDENCY_FILES.match(name) for name in change.files):
            note = "the change edits dependency files; the package index may also be at fault"
            return [Red(check, "dependency resolution", UNSORTED, resolution, note)]
        return [Red(check, "dependency resolution", ENVIRONMENT, resolution)]
    found = findings(output)
    if found:
        return sort_findings(check, found, change, base)
    unreachable = next((line for line in lines if STEP_ENVIRONMENT.search(line)), None)
    if unreachable:
        return [Red(check, check, ENVIRONMENT, unreachable.strip())]
    errors = [line for line in lines if re.search(r"##\[error\]|\berror\b|\bFAIL", line, re.IGNORECASE)]
    last = (errors or [line for line in lines if line.strip()] or [f"exit {code}, no output"])[-1]
    return [Red(check, check, UNSORTED, last.strip(), "no rule reads this output")]


def passed(output: str) -> int:
    return sum(int(n) for n in re.findall(r"^(?:=+ )?(?:\d+ failed, )?(\d+) passed\b", output, re.MULTILINE))


def log_jobs(text: str) -> dict[str, str]:
    """Split ``gh run view --log-failed`` output by job; any other text is one job."""
    jobs: dict[str, list[str]] = {}
    for line in text.splitlines():
        parts = line.split("\t", 2)
        job, message = (parts[0], parts[2].partition(" ")[2]) if len(parts) == 3 else ("log", line)
        jobs.setdefault(job, []).append(re.sub(r"\x1b\[[0-9;]*m", "", message))
    return {job: "\n".join(lines) for job, lines in jobs.items()}


def base_from_log(text: str) -> Base:
    jobs = log_jobs(text).values()
    tests = {signature(test, reason) for output in jobs for test, reason in base_failures.failures(output).items()}
    found: Counter[str] = Counter()
    for output in jobs:
        found |= Counter(finding_key(line) for _, line in findings(output))
    return Base(True, tests, found)


def sort_log(text: str, change: Change, base: Base) -> list[Red]:
    """One red per distinct failure of a saved log; a job that only repeats other jobs' results is left out."""
    jobs = log_jobs(text)
    summaries = {job for job, output in jobs.items() if "SHARDS_RESULT: failure" in output}
    reds: dict[tuple[str, str], Red] = {}
    for job, output in jobs.items():
        states_a_red = base_failures.failures(output) or findings(output)
        if job in summaries and len(jobs) > len(summaries) and not states_a_red:
            continue
        for red in sort_output(job, output, 1, change, base):
            reds.setdefault((red.cls, red.evidence), red)
    return list(reds.values())


def run(command: Sequence[str], cwd: Path, timeout: float = TIMEOUT_S) -> tuple[str, int]:
    """Output and exit code; a timeout, a kill or a missing program comes back as a line the rules read."""
    env = {**os.environ, "FULL": "1", "COLUMNS": "400", "PYTHONPATH": str(cwd / "src")}
    env.pop("MAKEFLAGS", None)
    try:
        process = subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            start_new_session=True,
        )
    except FileNotFoundError:
        return f"{command[0]}: command not found", 127
    try:
        output, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        output, _ = process.communicate()
        return f"{output}\n{command[0]} timed out after {timeout:.0f}s", 124
    if process.returncode < 0:
        return f"{output}\nKilled by signal {-process.returncode}", process.returncode
    return output, process.returncode


def static_checks(root: Path, files: Sequence[str]) -> list[tuple[str, list[str]]]:
    """(name, command) for the static checks a change calls for; file arguments are those that exist in root."""
    python = [name for name in files if name.endswith(".py") and (root / name).is_file()]
    product = any(name.startswith("src/") and name.endswith(".py") for name in files)
    if not python and not product:
        return []
    checks = [("comment ratchet", [sys.executable, "scripts/check_comment_ratchet.py"])]
    linted = [name for name in python if name.startswith(("src/", "tests/"))]
    if linted:
        checks.append(("ruff check", [sys.executable, "-m", "ruff", "check", "--output-format", "concise", *linted]))
        checks.append(("ruff format", [sys.executable, "-m", "ruff", "format", "--check", *linted]))
    if product:
        checks.append(("discipline", [sys.executable, "scripts/check_discipline.py", "--ci"]))
        checks.append(("mypy", [sys.executable, "-m", "mypy"]))
    return checks


def base_findings(root: Path, name: str, files: Sequence[str]) -> Base:
    try:
        with base_failures.base_checkout(root, select_tests.DEFAULT_BASE) as clone:
            return findings_at(clone, name, files)
    except (OSError, subprocess.SubprocessError):
        return Base()


def findings_at(tree: Path, name: str, files: Sequence[str]) -> Base:
    """What one static check reports in a checkout of the branch point."""
    command = dict(static_checks(tree, files)).get(name)
    if command is None:
        return Base(compared=True)
    output, code = run(command, tree)
    found = Counter(finding_key(line) for _, line in findings(output))
    return Base(code == 0 or bool(found), findings=found)


def test_step(root: Path, change: Change) -> tuple[list[Red], list[str]]:
    """(reds, reasons why the tests prove nothing)."""
    output, code = run(["make", "--no-print-directory", "test-changed"], root)
    if code == 0 and NO_SELECTION in output:
        return [], [f"empty selection: {NO_SELECTION}"]
    old = base_failures.comparison(output)
    reds = sort_output("tests", output, code, change, Base(old is not None, old or set()))
    if not reds and not passed(output):
        return reds, ["no test ran and passed"]
    return reds, []


def level_of(root: Path) -> tuple[str, bool, str]:
    """(level, judge-class, problem)."""
    try:
        table, trees = harness_level.load_table(root), harness_level.Trees(root)
        base = select_tests.DEFAULT_BASE
        sides = harness_level.diff_sides(trees, base, None)
        computed = harness_level.change_level(trees, table, sides, sides[0][0])
    except (harness_level.LevelError, harness_level.UnmatchedError, OSError) as error:
        return "unknown", False, f"level not computed: {error}"
    return computed.level, computed.judge, ""


def report(
    level: str, judge: bool, files: Sequence[str], reds: Sequence[Red], gaps: Sequence[str]
) -> dict[str, object]:
    status = RED if reds else UNVERIFIED if gaps else GREEN
    return {
        "status": status,
        "level": level,
        "judge_class": judge,
        "changed_files": list(files),
        "reds": [red.as_json() for red in reds],
        "unverified": list(gaps),
        "sibling_places": [],
        "sibling_places_source": "not listed until the flow map of task T12 exists",
    }


def text_of(result: Mapping[str, object], reds: Sequence[Red]) -> str:
    files = result["changed_files"]
    count = len(files) if isinstance(files, list) else 0
    judge = ", judge-class" if result["judge_class"] else ""
    lines = [f"check: {result['status']} (level {result['level']}{judge}, {count} changed files)"]
    for red in reds:
        note = f" ({red.note})" if red.note else ""
        lines.append(f"  [{red.cls}] {red.check}: {red.evidence[:300]}{note}")
    gaps = result["unverified"]
    lines.extend(f"  unverified: {gap}" for gap in (gaps if isinstance(gaps, list) else []))
    lines.append("sibling places: not listed (T12)")
    return "\n".join(lines)


def check(root: Path) -> tuple[dict[str, object], list[Red]]:
    files = select_tests.changed_files(select_tests.DEFAULT_BASE)
    level, judge, problem = level_of(root)
    gaps = [problem] if problem else []
    if not files:
        return report(level, judge, files, [], [*gaps, "no changed files: nothing was compared"]), []
    change = Change(files, related_by_import(root, files))
    reds, test_gaps = test_step(root, change)
    gaps += test_gaps
    for name, command in static_checks(root, files):
        output, code = run(command, root)
        if code:
            base = base_findings(root, name, files) if findings(output) else Base()
            reds += sort_output(name, output, code, change, base)
    return report(level, judge, files, reds, gaps), reds


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--log", type=Path, help="sort a saved log instead of running checks")
    parser.add_argument("--changed", type=Path, help="with --log: file listing the changed paths")
    parser.add_argument("--tree", type=Path, default=ROOT, help="with --log: checkout of the tested commit")
    at_base = parser.add_mutually_exclusive_group()
    at_base.add_argument("--base-log", type=Path, help="with --log: failed log of the branch point")
    at_base.add_argument("--base-green", action="store_true", help="with --log: the branch point passed")
    args = parser.parse_args(argv)
    if bool(args.log) != bool(args.changed):
        parser.error("--log and --changed go together")
    try:
        if args.log:
            files = args.changed.read_text(encoding="utf-8").split()
            base = Base(compared=args.base_green)
            if args.base_log:
                base = base_from_log(args.base_log.read_text(encoding="utf-8", errors="replace"))
            change = Change(files, related_by_import(args.tree, files))
            reds = sort_log(args.log.read_text(encoding="utf-8", errors="replace"), change, base)
            gaps = [] if reds else ["the log holds no red to sort; a saved log is never green"]
            result = report("not computed", False, files, reds, gaps)
        else:
            os.chdir(ROOT)
            result, reds = check(ROOT)
    except (OSError, subprocess.CalledProcessError) as error:
        sys.stderr.write(f"harness_check: {getattr(error, 'stderr', '') or error}\n")
        return 2
    sys.stdout.write(text_of(result, reds) + "\n")
    if args.log:
        sys.stdout.write(json.dumps(result, indent=2) + "\n")
    else:
        REPORT.parent.mkdir(parents=True, exist_ok=True)
        REPORT.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        sys.stdout.write(f"json: {ROOT / REPORT}\n")
    return EXIT[str(result["status"])]


if __name__ == "__main__":
    sys.exit(main())
