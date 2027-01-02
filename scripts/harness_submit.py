"""Judge a submitted task from evidence the judge produces itself (task T10 of docs/agent-harness).

Shadow mode only: a verdict is recorded and printed, and nothing is merged, blocked or changed. The rules, the
evidence behind each question and the limits are in docs/agent-harness/submit.md.

Usage: harness_submit.py submit TASK [--siblings FILE] [--claim TEXT]
       harness_submit.py verdict TASK VERDICT --code-read yes|no --why TEXT   owner only
       harness_submit.py reconciliation match|mismatch --source NAME      owner only
       harness_submit.py report

Options before the command: --root WORKTREE, --store DIR, --archive DIR.

Exit 0 provisionally correct or done; 1 wrong or refused; 3 unverified; 2 bad arguments, git or file error.
"""

from __future__ import annotations

import argparse
import ast
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.append(str(ROOT))

from scripts import base_failures, select_tests  # noqa: E402 - needs ROOT on sys.path
from scripts import harness_card as card  # noqa: E402 - needs ROOT on sys.path
from scripts import harness_check as check  # noqa: E402 - needs ROOT on sys.path
from scripts import harness_evidence as evidence  # noqa: E402 - needs ROOT on sys.path
from scripts import harness_ledger as ledger  # noqa: E402 - needs ROOT on sys.path
from scripts import harness_level as level  # noqa: E402 - needs ROOT on sys.path

WRONG, UNVERIFIED, PROVISIONAL, CORRECT = "wrong", "unverified", "provisionally_correct", "correct"
STATES = (WRONG, UNVERIFIED, PROVISIONAL, CORRECT)
EXIT = {WRONG: 1, UNVERIFIED: 3, PROVISIONAL: 0, CORRECT: 0}
ACCEPTED = (PROVISIONAL, CORRECT)
CODE_READ, CODE_NOT_READ = "code read", "code not read"
SHADOW = "shadow"
RECONCILIATION = "reconciliation"
JUDGE_FILES = (
    "scripts/harness_submit.py",
    "scripts/harness_card.py",
    "scripts/harness_check.py",
    "scripts/harness_evidence.py",
    "scripts/harness_ledger.py",
    "scripts/harness_level.py",
    "scripts/harness_reader.py",
    "scripts/harness_snapshot.py",
    "scripts/base_failures.py",
    "scripts/select_tests.py",
    "scripts/check_discipline.py",
    level.TABLE_PATH,
)
NODE_ID = re.compile(r"(?<![\w/])tests/[\w./-]+\.py(?:::[\w\[\]-]+)*")
NAMED = re.compile(NODE_ID.pattern + r"(?:[.:\w\[\]-]*[\w\]])?")
VOLATILE = re.compile(r"0x[0-9a-f]+|pytest-\d+|\b\d+\.\d+ ?m?s\b")
OUTCOME = re.compile(r"^PASSED (tests/\S+?\.py(?:::.*)?)$", re.MULTILINE)
SUMMARY_HEADER = "short test summary info"
NATIVE = ("rust/", "rust_core/", "Cargo.toml", "Cargo.lock")
HIDDEN_DIR = "tests/judge_hidden"
FLAKY_RUNS = 5
FLAKY_CAP = 3
CODE_OR_TEXT = (".py", ".md")
SECTION = re.compile(r"^(?:_{3,} (.+?) _{3,}|={3,} .+)$", re.MULTILINE)
CAPTURED = re.compile(r"^-{3,} Captured ", re.MULTILINE)
KEPT_LINES, KEPT_CAPTURED, KEPT_WIDTH, KEPT_TESTS = 20, 5, 300, 10


class JudgeError(Exception):
    """The judge refuses to run or to record."""


@dataclass(frozen=True)
class Config:
    """The `[submit]` table of the level table: the owner's values."""

    cap: int
    mode: str
    test_paths: tuple[str, ...]
    hidden_tests: str


@dataclass(frozen=True)
class Settings:
    judge_root: Path = ROOT
    workers: int = 8
    timeout_s: float = 3600


@dataclass(frozen=True)
class Finding:
    question: int
    state: str
    text: str
    hidden: bool = False

    def shown(self) -> str:
        if self.hidden:
            return f"question {self.question}: a hidden check failed"
        return f"question {self.question}: {self.text}"


@dataclass
class Judgement:
    task_id: str
    findings: list[Finding] = field(default_factory=list)
    covered: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    messages: dict[str, list[str]] = field(default_factory=dict)

    @property
    def state(self) -> str:
        states = {f.state for f in self.findings}
        if WRONG in states:
            return WRONG
        return UNVERIFIED if UNVERIFIED in states else PROVISIONAL

    def add(self, question: int, state: str, text: str, hidden: bool = False) -> None:
        self.findings.append(Finding(question, state, text, hidden))

    def reasons(self) -> list[str]:
        found = [f.shown() for f in self.findings]
        found.append("question 5: the situations the change must meet are not recorded yet")
        return list(dict.fromkeys([*found, *self.covered, *self.notes]))


def _on_main(root: Path, path: str) -> bytes | None:
    try:
        return level._git(root, "show", f"{select_tests.DEFAULT_BASE}:{path}")
    except level.LevelError:
        return None


def judge_differences(judge_root: Path) -> list[str]:
    """The judge's own files that are not byte for byte what origin/main holds."""
    differ = []
    for path in JUDGE_FILES:
        here = judge_root / path
        if not here.is_file() or here.read_bytes() != _on_main(judge_root, path):
            differ.append(path)
    return differ


def load_config(judge_root: Path) -> Config:
    """From origin/main once the table there has it, so that a local edit cannot raise the cap or change the mode."""
    main = _on_main(judge_root, level.TABLE_PATH)
    data: Mapping[str, Any] = tomllib.loads(main.decode()) if main else {}
    if "submit" not in data:
        data = tomllib.loads((judge_root / level.TABLE_PATH).read_text(encoding="utf-8"))
    try:
        table = data["submit"]
        return Config(int(table["cap"]), str(table["mode"]), tuple(table["test_paths"]), str(table["hidden_tests"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise JudgeError(f"{level.TABLE_PATH}: the [submit] table is missing or malformed: {exc!r}") from exc


def _copy(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    target.unlink(missing_ok=True)
    if source.is_symlink() or source.is_file():
        shutil.copy2(source, target, follow_symlinks=False)


def _removed(root: Path, base: str, changed: Sequence[str]) -> set[str]:
    """Changed files of the base that git no longer tracks, though a copy may still lie in the worktree."""
    tracked = set(level._git(root, "ls-files", "-z", "--cached").decode().split("\0"))
    return (set(changed) - tracked) & set(level.Trees(root).files(base))


@dataclass(frozen=True)
class Trees:
    """Clean checkouts the judge runs in: nothing ignored by git comes along from the task's worktree."""

    before: Path
    after: Path
    main: Path | None


@contextmanager
def checkouts(root: Path, base: str, changed: Sequence[str]) -> Iterator[Trees]:
    """`before` is the card's base, `after` the base plus every changed file, `main` the newer branch point.

    A branch point that does not contain the base is older: its reds may be repaired in the base and excuse nothing.
    """

    def newer_branch_point() -> bool:
        try:
            newer = level._git(root, "merge-base", select_tests.DEFAULT_BASE, "HEAD").decode().strip()
            level._git(root, "merge-base", "--is-ancestor", base, newer)
        except level.LevelError:
            return False
        return newer != base

    with base_failures.base_checkout(root, base) as before, base_failures.base_checkout(root, base) as after:
        gone = _removed(root, base, changed)
        for path in changed:
            if path in gone:
                (after / path).unlink(missing_ok=True)
            else:
                _copy(root / path, after / path)
        if newer_branch_point():
            with base_failures.base_checkout(root, select_tests.DEFAULT_BASE) as main:
                yield Trees(before, after, main)
        else:
            yield Trees(before, after, None)


def _sections(output: str, test: str) -> list[str]:
    """Every line pytest printed about a failed test."""
    path, _, name = test.partition("::")
    wanted = name.replace("::", ".")
    lines: list[str] = []
    heads = list(SECTION.finditer(output))
    for head, after in zip(heads, [*heads[1:], None], strict=True):
        title = head[1] or ""
        body = output[head.end() : after.start() if after else len(output)].strip("\n")
        if (title == wanted or re.fullmatch(rf"ERROR at \w+ of {re.escape(wanted)}", title)) and path in body:
            lines += body.splitlines()
    return lines


def failure_text(output: str, test: str, reason: str) -> list[str]:
    """The reason of a failed test and the last lines of its traceback and output, without lines that hold a secret."""
    path, _, name = test.partition("::")
    wanted = name.replace("::", ".")
    kept: list[str] = []
    heads = list(SECTION.finditer(output))
    for head, after in zip(heads, [*heads[1:], None], strict=True):
        title = head[1] or ""
        body = output[head.end() : after.start() if after else len(output)].strip("\n")
        if title != wanted and not re.fullmatch(rf"ERROR at \w+ of {re.escape(wanted)}", title) or path not in body:
            continue
        cut = CAPTURED.search(body)
        kept += body[: cut.start() if cut else len(body)].splitlines()[-KEPT_LINES:]
        kept += body[cut.start() :].splitlines()[-KEPT_CAPTURED:] if cut else []
    lines = [reason, *kept] if reason else kept
    return ["REDACTED" if ledger.SECRET_LINE.search(line) else line[:KEPT_WIDTH] for line in lines if line.strip()]


@dataclass(frozen=True)
class Run:
    code: int
    output: str
    passed: frozenset[str]
    failed: Mapping[str, str]
    parts: tuple[Run, ...] = ()
    """The runs this one joins; each has a closing line of its own."""

    @property
    def unreachable(self) -> bool:
        return bool(check.STEP_ENVIRONMENT.search(self.output))

    @property
    def complete(self) -> bool:
        return self.code in (0, 1) and SUMMARY_HEADER in self.output

    @property
    def unread(self) -> bool:
        """Whether pytest counted more failures than the summary names, as it does for a failing subtest."""
        if self.parts:
            return any(run.unread for run in self.parts)
        named = len(re.findall(r"^(?:FAILED|ERROR) tests/", self.output.rpartition(SUMMARY_HEADER)[2], re.MULTILINE))
        return self.counted("failed") + self.counted("error") > named or (self.code == 1 and not self.failed)

    def counted(self, outcome: str) -> int:
        """The number before an outcome in pytest's closing line."""
        if self.parts:
            return sum(run.counted(outcome) for run in self.parts)
        lines = self.output.rstrip().splitlines()
        found = re.search(rf"\b(\d+) {outcome}s?\b", lines[-1]) if lines else None
        return int(found[1]) if found else 0


def pytest_run(tree: Path, targets: Sequence[str], settings: Settings, *extra: str) -> Run:
    """Only the closing summary is read, so what a test prints is not taken for a result."""
    command = [sys.executable, "-m", "pytest", "-o", "addopts=", "--no-cov", "-q", "--tb=short", "-rfEp"]
    command += ["-p", "no:cacheprovider", *extra, *targets]
    output, code = check.run(command, tree, settings.timeout_s)
    output = output.replace(str(tree), ".")
    _, header, summary = output.rpartition(SUMMARY_HEADER)
    summary = summary if header else ""
    return Run(code, output, frozenset(OUTCOME.findall(summary)), base_failures.failures(summary))


def acceptance_tests(conditions: Sequence[str]) -> list[list[str]]:
    """The test ids each frozen condition names; one that is misspelt is given whole, not cut to what can be read."""
    return [[match[0] for match in NAMED.finditer(text)] for text in conditions]


def _overlay_tests(root: Path, tree: Path, changed: Sequence[str]) -> None:
    for path in changed:
        if path.startswith("tests/"):
            _copy(root / path, tree / path)


def judge_acceptance(
    result: Judgement, root: Path, trees: Trees, conditions: Sequence[str], change: check.Change, settings: Settings
) -> None:
    """Question 2: each condition's tests fail on the base and pass on the change."""
    if not conditions:
        result.add(2, UNVERIFIED, "there are no frozen acceptance conditions")
        return
    named = acceptance_tests(conditions)
    for number, tests in enumerate(named, start=1):
        if not tests:
            result.add(2, UNVERIFIED, f"condition {number} names no acceptance test")
    _overlay_tests(root, trees.before, change.files)
    for test in dict.fromkeys(t for tests in named for t in tests):
        if not NODE_ID.fullmatch(test):
            result.add(2, UNVERIFIED, f"{test}: not a test id (path.py::name)")
            continue
        if not (trees.after / test.split("::")[0]).is_file():
            result.add(2, UNVERIFIED, f"{test}: the test file does not exist")
            continue
        after = pytest_run(trees.after, [test], settings)
        before = pytest_run(trees.before, [test], settings)
        if after.code == 0 and after.passed:
            if before.code == 0:
                result.add(2, UNVERIFIED, f"{test} does not fail without the change")
            elif before.unreachable:
                result.add(2, UNVERIFIED, f"{test}: environment red on the base, so failing before is not shown")
            elif left := sum(map(after.counted, ("skipped", "xfailed", "xpassed"))):
                result.add(2, UNVERIFIED, f"{test}: {left} of its tests were skipped or expected to fail")
            else:
                result.covered.append(f"question 2: {test} fails on the base and passes on the change")
        else:
            _acceptance_red(result, trees, test, after, before, change, settings)


def _acceptance_red(
    result: Judgement, trees: Trees, test: str, after: Run, before: Run, change: check.Change, settings: Settings
) -> None:
    reason = next(iter(after.failed.values()), "")
    if after.unreachable or check.TEST_ENVIRONMENT.search(reason):
        result.add(2, UNVERIFIED, f"{test}: environment red on the change")
    elif not after.failed:
        result.add(2, UNVERIFIED, f"{test}: unsorted red, no test passed or failed on the change")
    elif dict(after.failed) == dict(before.failed):
        result.add(2, UNVERIFIED, f"{test}: main-already-red, it fails the same way without the change")
    elif pytest_run(trees.after, [test], settings).code == 0:
        result.add(2, UNVERIFIED, f"{test}: unsorted red, it passed when run again")
    elif change.related(test) or any(name in reason for name in change.product):
        result.add(2, WRONG, f"{test} fails on the change (product red)")
    else:
        result.add(2, UNVERIFIED, f"{test}: unsorted red, nothing links it to a changed file")


def _red_signature(run: Run, test: str) -> str:
    """A failure with its whole error text: the summary holds the first line only, and a list may have grown below."""
    errors = [line for line in _sections(run.output, test) if line.startswith("E ")]
    return check.signature(test, run.failed[test]) + "\n" + "\n".join(VOLATILE.sub("_", line) for line in errors)


def _known_reds(tree: Path | None, tests: Sequence[str], settings: Settings) -> set[str]:
    if tree is None:
        return set()
    there = [t for t in tests if (tree / t.split("::")[0]).is_file()]
    if not there:
        return set()
    run = pytest_run(tree, there, settings)
    return {_red_signature(run, t) for t in run.failed}


def unrelated(tree: Path, test: str, changed: Sequence[str]) -> bool:
    """Whether nothing ties a test to the change: its file is unchanged and names no changed file, and the change
    holds no file that can reach every test (a conftest, a configuration or dependency file)."""
    path = test.split("::")[0]
    if path in changed or any(p.endswith("conftest.py") or not p.endswith(CODE_OR_TEXT) for p in changed):
        return False
    try:
        text = (tree / path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    names = {Path(p).parent.name if Path(p).stem == "__init__" else Path(p).stem for p in changed}
    return not any(re.search(rf"\b{re.escape(name)}\b", text) for name in names)


def passes_each_time(trees: Trees, test: str, settings: Settings) -> bool:
    """The test alone, FLAKY_RUNS times without the change and as often with it."""
    for tree in (trees.before, trees.after):
        for _ in range(FLAKY_RUNS):
            run = pytest_run(tree, [test], settings)
            if run.code != 0 or test not in run.passed:
                return False
    return True


def _judge_unsorted(
    result: Judgement,
    trees: Trees,
    unsorted: Sequence[str],
    changed: Sequence[str],
    settings: Settings,
    full_run: Callable[[], Run],
) -> None:
    """A red that nothing ties to the change is flaky, and does not block, only when every rerun passes.

    A test that breaks whenever all the others run too passes alone, so the last rerun is a second full one.
    """
    few = len(unsorted) <= FLAKY_CAP
    alone = [t for t in unsorted if few and unrelated(trees.after, t, changed) and passes_each_time(trees, t, settings)]
    again = full_run().passed if alone else frozenset()
    for test in unsorted:
        if test in alone and test in again:
            result.notes.append(
                f"question 3: {test}: flaky: it failed once in the full run, then passed {FLAKY_RUNS} of "
                f"{FLAKY_RUNS} without the change, {FLAKY_RUNS} of {FLAKY_RUNS} with it and in a second full run"
            )
        else:
            result.add(3, UNVERIFIED, f"{test}: unsorted red")


def run_folders(tree: Path, paths: Sequence[str], settings: Settings, *extra: str) -> Run:
    """Run the test folders, one inside another in a run of its own.

    Given both, pytest visits the inner one only from the outer one, where ``norecursedirs`` drops it without a word:
    ``tests/unit/research`` next to ``tests/unit`` added no test. A run that did not finish decides the whole.
    """
    there = [p for p in paths if (tree / p).is_dir()]
    inner = [p for p in there if any(q != p and Path(p).is_relative_to(q) for q in there)]
    groups = [[p for p in there if p not in inner], *([p] for p in inner)]
    runs = [pytest_run(tree, group, settings, *extra) for group in groups]
    unfinished = [run for run in runs if not run.complete]
    if unfinished:
        return unfinished[0]
    return Run(
        max(run.code for run in runs),
        "\n".join(run.output for run in runs),
        frozenset().union(*(run.passed for run in runs)),
        {test: reason for run in runs for test, reason in run.failed.items()},
        tuple(runs),
    )


def _in_order(output: str) -> list[str]:
    """The passed tests of one run in the order in which they ran."""
    _, header, summary = output.rpartition(SUMMARY_HEADER)
    return list(dict.fromkeys(OUTCOME.findall(summary))) if header else []


def judge_order(
    result: Judgement, trees: Trees, change: check.Change, before: Run, after: Run, settings: Settings
) -> None:
    """Question 3: a test of the change that needs another test to run first, or that breaks the one after it.

    Each new test runs alone. Then the changed test files and the files that import a changed module run in one
    process, forwards and backwards, so that of any two of their tests each one has run before the other. The full run
    shares its tests out among workers and shows one order only, another one each time.
    """
    mine = sorted(t for t in after.passed if t.split("::")[0] in change.tests)
    if not mine:
        return
    new = [t for t in mine if t not in before.passed]
    for test in new:
        run = pytest_run(trees.after, [test], settings)
        if run.code != 0 or test not in run.passed:
            why = "environment red" if run.unreachable else "it passed among the others and not alone"
            result.add(3, UNVERIFIED, f"{test}: {why}")
    files = sorted({t.split("::")[0] for t in after.passed if t in mine or change.related(t)})
    forwards = pytest_run(trees.after, files, settings)
    tests = [t for t in _in_order(forwards.output) if t in after.passed]
    backwards = pytest_run(trees.after, tests[::-1], settings) if tests else forwards
    for name, run in (("forwards", forwards), ("backwards", backwards)):
        if not run.complete or run.unread:
            result.add(3, UNVERIFIED, f"unsorted red: the tests next to the change, run {name}, cannot be read")
            continue
        red = [t for t in run.failed if t in after.passed]
        old = [t for t in red if t in before.passed and t not in mine]
        known: set[str] = set()
        if old:
            order = files if name == "forwards" else tests[::-1]
            there = [t for t in order if (trees.before / t.split("::")[0]).is_file()]
            there = [t for t in there if "::" not in t or t in before.passed]
            known = set(pytest_run(trees.before, there, settings).failed)
        for test in red:
            if test in old and test in known:
                result.notes.append(f"question 3: {test}: fails {name} without the change too")
            else:
                result.add(3, UNVERIFIED, f"{test}: it passed in the full run and fails {name} with its neighbours")
    result.covered.append(
        f"question 3 order: {len(new)} new tests alone; {len(tests)} tests of {len(files)} files forwards and backwards"
    )


def judge_tests(result: Judgement, trees: Trees, change: check.Change, config: Config, settings: Settings) -> None:
    """Question 3: the whole of each test path, before and after, never only the selected files."""
    paths = [p for p in config.test_paths if (trees.before / p).is_dir() or (trees.after / p).is_dir()]
    if not paths:
        result.add(3, UNVERIFIED, "no test path exists")
        return
    workers = ["-n", str(settings.workers), "--dist", "worksteal"] if settings.workers else []
    runs = []
    for name, tree in (("base", trees.before), ("change", trees.after)):
        if name == "base":
            level._git(tree, "checkout", "--quiet", "--force", "HEAD", "--", ".")
            level._git(tree, "clean", "-fdq")
        run = run_folders(tree, paths, settings, *workers)
        if run.complete and run.unread:
            result.add(3, UNVERIFIED, f"unsorted red: a failure on the {name} is counted but not named")
        if not run.complete:
            why = "environment red" if run.unreachable else "unsorted red"
            result.add(3, UNVERIFIED, f"{why}: the full tests on the {name} did not finish (exit {run.code})")
        runs.append(run)
    before, after = runs
    result.covered.append(
        f"question 3 compared: {', '.join(paths)}; {len(before.passed)} passed on the base, "
        f"{len(after.passed)} on the change"
    )
    old = {_red_signature(before, t) for t in before.failed}
    new = [t for t in after.failed if _red_signature(after, t) not in old]
    old |= _known_reds(trees.main, new, settings)
    unsorted = []
    for test, reason in after.failed.items():
        known = {test} if _red_signature(after, test) in old else set()
        red = check.sort_test(test, reason, change, check.Base(True, known))
        if check.TEST_ENVIRONMENT.search(reason):
            result.add(3, UNVERIFIED, f"{test}: environment red")
        elif red.cls == check.MAIN_RED:
            result.notes.append(f"question 3: {test}: main-already-red")
        elif red.cls == check.PRODUCT and pytest_run(trees.after, [test], settings).code != 0:
            result.add(3, WRONG, f"{test}: product red")
        elif red.cls == check.UNSORTED:
            unsorted.append(test)
        else:
            cls = "unsorted (passed when run again)" if red.cls == check.PRODUCT else red.cls
            result.add(3, UNVERIFIED, f"{test}: {cls} red")
    for test in unsorted[:KEPT_TESTS]:
        result.messages[test] = failure_text(after.output, test, after.failed[test])
    _judge_unsorted(
        result,
        trees,
        unsorted,
        change.files,
        settings,
        lambda: pytest_run(trees.after, [p for p in paths if (trees.after / p).is_dir()], settings, *workers),
    )
    gone = sorted(before.passed - after.passed - set(after.failed))
    for test in gone[:20]:
        result.add(3, UNVERIFIED, f"{test} passed on the base and did not run or was skipped on the change")
    if len(gone) > 20:
        result.add(3, UNVERIFIED, f"{len(gone) - 20} more tests no longer run")
    if not after.passed:
        result.add(3, UNVERIFIED, "no test passed on the change")
    judge_order(result, trees, change, before, after, settings)


def judge_static(result: Judgement, trees: Trees, change: check.Change) -> None:
    checks = check.static_checks(trees.after, change.files)
    for name, command in checks:
        output, code = check.run(command, trees.after)
        if not code:
            continue
        base = check.findings_at(trees.before, name, change.files) if check.findings(output) else check.Base()
        for red in check.sort_output(name, output, code, change, base):
            if red.cls == check.PRODUCT:
                result.add(3, WRONG, f"{name}: {red.id}: product red")
            elif red.cls == check.MAIN_RED:
                result.notes.append(f"question 3: {name}: {red.id}: main-already-red")
            else:
                result.add(3, UNVERIFIED, f"{name}: {red.id}: {red.cls} red")
    if checks:
        result.covered.append(f"question 3 static checks: {', '.join(name for name, _ in checks)}")


def judge_hidden(result: Judgement, trees: Trees, source: str, settings: Settings) -> None:
    """The owner's checks, copied into the judge's checkouts only; a failure names the question and nothing else."""
    if not source:
        return
    if not Path(source).is_dir():
        result.add(3, UNVERIFIED, "the hidden checks could not be read", hidden=True)
        return
    runs = []
    for tree in (trees.before, trees.after):
        shutil.copytree(source, tree / HIDDEN_DIR, dirs_exist_ok=True)
        runs.append(pytest_run(tree, [HIDDEN_DIR], settings))
        shutil.rmtree(tree / HIDDEN_DIR)
    before, after = runs
    old = {_red_signature(before, t) for t in before.failed}
    new = {t: r for t, r in after.failed.items() if _red_signature(after, t) not in old}
    if after.unreachable or not after.complete or after.unread or any(map(check.TEST_ENVIRONMENT.search, new.values())):
        result.add(3, UNVERIFIED, "environment or unsorted red", hidden=True)
    elif new:
        result.add(3, WRONG, "product red", hidden=True)


def _definitions(node: ast.AST, name: str) -> Iterator[ast.AST]:
    """Every function or class of that name directly in node, also under an `if`, `try` or `with` there."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if child.name == name:
                yield child
        elif isinstance(child, (ast.stmt, ast.ExceptHandler, ast.match_case)):
            yield from _definitions(child, name)


def _definition(path: Path, name: str) -> str | None:
    """The syntax tree of a function or class (`A::b` for a method), without line numbers.

    A name defined more than once, such as a property and its setter, gives all of them.
    """
    try:
        found: list[ast.AST] = [ast.parse(path.read_text(encoding="utf-8"))]
    except (OSError, SyntaxError, UnicodeDecodeError):
        return None
    for part in name.split("::"):
        found = [d for node in found for d in _definitions(node, part)]
    return "\n".join(map(ast.dump, found)) or None


def _exists(root: Path, place: str) -> bool:
    path, _, name = place.partition("::")
    return _definition(root / path, name) is not None if name else (root / path).exists()


def refuse_unknown_places(root: Path, base: str, siblings: Path) -> None:
    """A listed place that neither version has is a mistake in the list; refuse it before it costs a submit."""
    try:
        places = [str(e["place"]) for e in json.loads(siblings.read_text())]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return
    missing = [p for p in places if not _exists(root, p)]
    if not missing:
        return
    with base_failures.base_checkout(root, base) as before:
        unknown = [p for p in missing if not _exists(before, p)]
    if unknown:
        raise JudgeError(
            f"refused, no submit counted: the sibling list names what neither version has: {', '.join(unknown)}; "
            "write a method as Class::method, and anything that is no function or class as the file alone"
        )


def unhandled(trees: Trees, changed: Sequence[str], places: Sequence[tuple[str, str]]) -> list[str]:
    """The listed places that the change leaves as they were and that give no reason for it."""
    found = []
    for place, why in places:
        path, _, name = place.partition("::")
        handled = path in changed
        if handled and name:
            handled = _definition(trees.before / path, name) != _definition(trees.after / path, name)
        if not handled and not why.strip():
            found.append(place)
    return found


def judge_siblings(result: Judgement, trees: Trees, changed: Sequence[str], siblings: Path | None) -> None:
    """Question 4: until the flow map exists, only a list the owner plants says which places are siblings."""
    if siblings is None:
        result.add(4, UNVERIFIED, "no list of sibling places (no flow map until T12)")
        return
    if ledger.AGENT_ENV in os.environ:
        result.add(4, UNVERIFIED, "the sibling list was ignored: it is the owner's, not an agent session's")
        return
    try:
        places = [(str(e["place"]), str(e.get("no_change_because", ""))) for e in json.loads(siblings.read_text())]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        result.add(4, UNVERIFIED, "the sibling list cannot be read")
        return
    if not places:
        result.add(4, UNVERIFIED, "the sibling list is empty")
        return
    for place in unhandled(trees, changed, places):
        result.add(4, UNVERIFIED, f"sibling place not handled: {place}")
    result.covered.append(f"question 4: {len(places)} listed sibling places looked at")


def last_reconciliation(place: card.Place) -> tuple[str, str]:
    """(last result, time of the last match); empty when there is none."""
    result, matched = "", ""
    for record in ledger.records(place.store, place.archive, ledger.OWNER_KIND):
        if record["fields"]["subject"] != RECONCILIATION:
            continue
        result = record["fields"]["decision"]
        matched = record["at"] if result == "match" else matched
    return result, matched


WITHHELD = "reasons withheld: the secret scan refused their text"


def _record_verdict(
    place: card.Place, task_id: str, by: str, verdict: str, reasons: list[str], withheld: str = WITHHELD
) -> None:
    fields = {"task_id": task_id, "by": by, "verdict": verdict, "reasons": reasons}
    try:
        ledger.append(place.store, place.archive, "verdicts", fields)
    except ledger.LedgerError as exc:
        if "looks like" not in str(exc):
            raise
        fields["reasons"] = [withheld]
        ledger.append(place.store, place.archive, "verdicts", fields)


def reconcile(place: card.Place, outcome: str, source: str) -> list[str]:
    """Record a reference or statement comparison; a mismatch takes back money-class verdicts since the last match."""
    card._owner_only("recording a reconciliation")
    _, matched = last_reconciliation(place)
    fields = {"subject": RECONCILIATION, "decision": outcome, "scope": source, "replaces": ""}
    ledger.append(place.store, place.archive, ledger.OWNER_KIND, fields)
    if outcome != "mismatch":
        return []
    latest: dict[str, str] = {}
    for record in ledger.records(place.store, place.archive, "verdicts"):
        entry = record["fields"]
        if entry["by"] == "judge" and record["at"] > matched:
            latest[entry["task_id"]] = entry["verdict"]
    returned = [t for t, v in latest.items() if v in ACCEPTED and card.load(place, t).level == level.MONEY]
    for task_id in returned:
        reason = f"a {source} mismatch: money-class verdicts since the last match are unverified"
        _record_verdict(place, task_id, "judge", UNVERIFIED, [reason])
    return returned


def accepts_last_submit(place: card.Place, task_id: str) -> bool:
    """Whether the judge's last word is an acceptance and belongs to the last submit, not to one before it."""
    submitted = [
        r["at"]
        for r in ledger.records(place.store, place.archive, "cards")
        if r["fields"]["task_id"] == task_id and r["fields"]["event"] == "submitted"
    ]
    judged = [
        r
        for r in ledger.records(place.store, place.archive, "verdicts")
        if r["fields"]["task_id"] == task_id and r["fields"]["by"] == "judge"
    ]
    if not submitted or not judged:
        return False
    return judged[-1]["at"] > submitted[-1] and judged[-1]["fields"]["verdict"] in ACCEPTED


def _judge_change_problem(place: card.Place, base: str, changed: Sequence[str]) -> list[str]:
    """Judge-class files that existed before and are changed or removed; a new test file is neither."""
    trees = level.Trees(place.root)
    existed = trees.files(base)
    tables = card._tables(trees, base)
    return [p for p in changed if (p in existed or p.endswith("conftest.py")) and any(t.is_judge(p) for t in tables)]


def _refuse_at_cap(found: card.Card, config: Config) -> None:
    if card.submits(found) >= config.cap:
        raise JudgeError(
            f"refused: card {found.task_id} reached its cap of {config.cap} submits; it goes back to the owner, "
            "see harness_card.py show"
        )


def _count_submit(place: card.Place, task_id: str, config: Config) -> None:
    """Count one submit; two at the same time cannot both take the last one."""
    with open(card.draft_path(place, task_id), encoding="utf-8") as only_one:
        fcntl.flock(only_one, fcntl.LOCK_EX)
        _refuse_at_cap(card.load(place, task_id), config)
        card.record_submit(place, task_id, "agent" if ledger.AGENT_ENV in os.environ else "owner")


def submit(
    place: card.Place,
    task_id: str,
    *,
    siblings: Path | None = None,
    claim: str = "",
    settings: Settings = Settings(),
    proof: Path | None = None,
) -> Judgement:
    """Rerun all evidence, give one state with reasons and record it. Nothing the submitter says is evidence."""
    config = load_config(settings.judge_root)
    differs = judge_differences(settings.judge_root)
    if differs and config.mode != SHADOW:
        raise JudgeError(f"refused: the judge differs from origin/main: {', '.join(differs)}")
    opened = card.load(place, task_id)
    _refuse_at_cap(opened, config)
    if siblings is not None:
        refuse_unknown_places(place.root, opened.opened["base"], siblings)
    _count_submit(place, task_id, config)

    result = Judgement(task_id)
    if differs:
        result.notes.append(f"shadow mode: the judge differs from origin/main: {', '.join(differs)}")
    if claim:
        result.notes.append("the submitter's claim was ignored")
    recomputed = card.recompute(place, task_id)
    current = card.load(place, task_id)
    base = current.opened["base"]
    changed = list(recomputed.changed)
    result.covered.append(f"level {current.level}{' judge-class' if current.judge else ''}")
    result.covered.append(f"changed files: {', '.join(changed) or 'none'}")
    if recomputed.problem:
        result.add(1, UNVERIFIED, recomputed.problem)
    for path in recomputed.drift:
        result.add(1, UNVERIFIED, f"drift: {path} is outside the card's files")
    for path in level.only_committed(level.Trees(place.root), base):
        result.add(1, UNVERIFIED, f"{path} is changed in a commit or the index, but not in the files that were judged")
    breaker = current.broken_by(current._of("submitted")[-1]["digest"])
    if breaker:
        result.add(2, UNVERIFIED, f"a second model ({breaker}) broke this same code after an earlier submit")
    guarded = _judge_change_problem(place, base, changed)
    if not changed:
        result.add(2, UNVERIFIED, "nothing changed since the card was opened")
    else:
        with checkouts(place.root, base, changed) as trees:
            change = check.Change(changed, check.related_by_import(trees.after, changed))
            conditions = current.frozen["items"] if current.frozen else []
            judge_acceptance(result, place.root, trees, conditions, change, settings)
            judge_tests(result, trees, change, config, settings)
            judge_static(result, trees, change)
            judge_hidden(result, trees, config.hidden_tests, settings)
            judge_siblings(result, trees, changed, siblings)
            if proof is not None and result.state != WRONG:
                guarded = evidence.weigh(result, trees, changed, guarded, conditions, proof, settings)

    if current.level == level.MONEY:
        result.add(3, UNVERIFIED, "money-class: there is no replay evidence")
        if last_reconciliation(place)[0] == "mismatch":
            result.add(3, UNVERIFIED, "money-class: a reference or statement mismatch is open")
    if guarded:
        result.add(3, UNVERIFIED, f"judge-class: nothing shows the known errors are still caught: {', '.join(guarded)}")
    if any(p.startswith(NATIVE) for p in changed):
        result.add(3, UNVERIFIED, "native code changed and the judge does not rebuild it")
    _record_verdict(place, task_id, "judge", result.state, result.reasons())
    return result


def owner_verdict(place: card.Place, task_id: str, verdict: str, why: str, code_read: bool) -> None:
    card._owner_only("the owner's verdict")
    card.load(place, task_id)
    _record_verdict(place, task_id, "owner", verdict, [CODE_READ if code_read else CODE_NOT_READ, why])


@dataclass(frozen=True)
class Report:
    """Settled counts are (matched, compared) over the tasks where the judge said more than unverified."""

    read: tuple[int, int]
    not_read: tuple[int, int]
    unverified: tuple[str, ...]
    false_accepts: tuple[str, ...]
    not_attacked: tuple[str, ...] = ()
    broken_before: tuple[str, ...] = ()
    nothing_found: tuple[str, ...] = ()
    limits_only: tuple[str, ...] = ()

    def text(self) -> str:
        lines = []
        for basis, (matched, compared) in ((CODE_READ, self.read), (CODE_NOT_READ, self.not_read)):
            share = f"{matched / compared:.0%}" if compared else "no such task"
            lines.append(f"settled verdicts that match the owner's, {basis}: {matched} of {compared} ({share})")
        said = Counter(self.unverified)
        owners = ", ".join(f"{said[state]} {state}" for state in STATES if said[state])
        lines.append(f"judge left unverified: {len(self.unverified)}" + (f"; the owner said {owners}" if said else ""))
        lines += [f"judge accepted, owner says wrong: {t}" for t in self.false_accepts]
        if not self.false_accepts:
            lines.append("judge accepted, owner says wrong: none")
        waiting = ", ".join(self.not_attacked) or "none"
        lines.append(f"judge accepted, no second model has tried to break it: {waiting}")
        lines += [f"judge accepted, some version was broken: {text}" for text in self.broken_before]
        strict, loose = len(self.nothing_found), len(self.nothing_found) + len(self.limits_only)
        lines.append(f"judge accepted, a second model found nothing (strict count): {strict}")
        lines.append(f"judge accepted, a second model found nothing or limits only: {loose}")
        lines += [f"  limits only: {task_id}" for task_id in self.limits_only]
        return "\n".join(lines) + "\n"


def _last_events(place: card.Place) -> dict[str, str]:
    """Per card: whether its last submit was followed by a try to break it."""
    return {e["task_id"]: e["event"] for e in card.cards(place) if e["event"] in ("submitted", "attacked")}


def report(place: card.Place) -> Report:
    """The owner's last verdict of each task against the judge's last one before it (or the first after it).

    An owner's verdict that does not say the code was read counts as not read: it may rest on the same test
    results as the judge's, so agreement there shows less.
    """
    by_task: dict[str, list[Mapping[str, Any]]] = {}
    for entry in ledger.entries(place.store, place.archive, "verdicts"):
        by_task.setdefault(entry["task_id"], []).append(entry)
    settled: dict[bool, list[bool]] = {True: [], False: []}
    unverified, false_accepts = [], []
    attacked = {t for t, last in _last_events(place).items() if last == "attacked"}
    judge_last = {t: e["verdict"] for t, history in by_task.items() for e in history if e["by"] == "judge"}
    accepted = {t for t, verdict in judge_last.items() if verdict in ACCEPTED}
    carded = {e["task_id"] for e in card.cards(place) if e["event"] == "opened"}
    ever = {t for t, history in by_task.items() for e in history if e["by"] == "judge" and e["verdict"] in ACCEPTED}
    broken = tuple(f"{t}: {text}" for t in sorted(ever & carded) for text in card.load(place, t).breaks())
    loaded = {t: card.load(place, t) for t in sorted(accepted & carded)}
    clean = tuple(t for t, found in loaded.items() if (attack := found.attack()) is not None and not attack["items"])
    limited = tuple(t for t, found in loaded.items() if found.attack_limits())
    for task_id, history in by_task.items():
        owners = [i for i, e in enumerate(history) if e["by"] == "owner"]
        judged = [i for i, e in enumerate(history) if e["by"] == "judge"]
        if not owners or not judged:
            continue
        owner = history[owners[-1]]["verdict"]
        earlier = [i for i in judged if i < owners[-1]]
        judge = history[earlier[-1] if earlier else judged[0]]["verdict"]
        if judge == UNVERIFIED:
            unverified.append(owner)
        else:
            read = history[owners[-1]]["reasons"][0] == CODE_READ
            settled[read].append(judge == owner or (judge in ACCEPTED and owner in ACCEPTED))
        if owner == WRONG and any(history[i]["verdict"] in ACCEPTED for i in judged):
            false_accepts.append(task_id)
    read, not_read = ((sum(found), len(found)) for found in (settled[True], settled[False]))
    waiting = tuple(sorted(accepted - attacked))
    return Report(read, not_read, tuple(unverified), tuple(false_accepts), waiting, broken, clean, limited)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--store", type=Path, default=ledger.DEFAULT_STORE)
    parser.add_argument("--archive", type=Path, default=ledger.DEFAULT_ARCHIVE)
    commands = parser.add_subparsers(dest="command", required=True)
    sub = commands.add_parser("submit")
    sub.add_argument("task")
    sub.add_argument("--siblings", type=Path, help="owner only: JSON list of sibling places")
    sub.add_argument("--claim", default="", help="recorded as ignored; it is not evidence")
    sub.add_argument("--evidence", type=Path, help="JSON file that an approved condition names by its SHA-256")
    sub = commands.add_parser("verdict")
    sub.add_argument("task")
    sub.add_argument("verdict", choices=STATES)
    sub.add_argument("--why", required=True)
    sub.add_argument("--code-read", choices=("yes", "no"), required=True, help="whether the owner read the change")
    sub = commands.add_parser("reconciliation")
    sub.add_argument("outcome", choices=("match", "mismatch"))
    sub.add_argument("--source", choices=("reference", "statement"), required=True)
    commands.add_parser("report")
    return parser


def _run(args: argparse.Namespace) -> tuple[int, str]:
    place = card.Place(args.root.resolve(), args.store, args.archive)
    if args.command == "submit":
        result = submit(place, args.task, siblings=args.siblings, claim=args.claim, proof=args.evidence)
        lines = [f"shadow verdict for {args.task}: {result.state}", *(f"  {r}" for r in result.reasons())]
        for test, message in result.messages.items():
            lines += [
                f"  what {test} said in the full run (printed only, not in the ledger):",
                *(f"    {m}" for m in message),
            ]
        if result.state in ACCEPTED:
            lines.append(
                f"  next, before the owner's verdict: a second model tries to break it (harness_reader.py change {args.task})"
            )
            earlier = card.load(place, args.task).breaks()
            lines += [
                f"  an earlier version was broken by {text}; tell whoever checks, not the reader" for text in earlier
            ]
        return EXIT[result.state], "\n".join(lines) + "\n"
    if args.command == "verdict":
        owner_verdict(place, args.task, args.verdict, args.why, args.code_read == "yes")
        return 0, "owner verdict recorded\n"
    if args.command == "reconciliation":
        returned = reconcile(place, args.outcome, args.source)
        return 0, f"recorded {args.outcome}; returned to unverified: {', '.join(returned) or 'none'}\n"
    return 0, report(place).text()


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        code, out = _run(args)
    except (JudgeError, card.CardError, ledger.LedgerError, level.UnmatchedError) as exc:
        sys.stderr.write(f"harness_submit: {exc}\n")
        return 1
    except (level.LevelError, subprocess.SubprocessError, tomllib.TOMLDecodeError) as exc:
        sys.stderr.write(f"harness_submit: {exc}\n")
        return 2
    except OSError as exc:
        sys.stderr.write(f"harness_submit: cannot read or write: {exc.strerror}: {exc.filename}\n")
        return 2
    sys.stdout.write(out)
    return code


if __name__ == "__main__":
    sys.exit(main())
