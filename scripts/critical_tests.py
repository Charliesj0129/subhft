"""Select, classify and run the critical unit tests for the fast pull request feedback job.

The critical set is the unit-test files that exercise money-safety code: risk, order, execution, gateway, storm
guard, position and price conversion. scripts/critical_tests.toml declares each domain by the source packages a test
imports, by test file names and by directories. Domain membership is decided by that evidence and never by how fast a
test runs. Every test file in a domain must be named in [critical].files, or in a [[deferred]] entry with a reason, so a
new test file in a domain fails the check until a person classifies it. The full suite (make test-unit-ci) still runs
every test; this set only gives an early answer.

pytest is given the directory tests/unit and this module as a plugin, not one argument per file: pytest 9 walks the
whole directory once for every file argument, so 600 arguments spent 107 s collecting and the directory plus an
ignore hook spends 4 s.

Commands:
  check              fail when a domain test file is unclassified or the manifest is inconsistent
  select --shard I/N print the critical test files of shard I of N, one per line, balanced by weight
  run --shard I/N    run pytest on that shard without coverage and fail closed: a failing run, zero collected tests,
                     a listed file that ran no test and a run that passed nothing all exit non-zero

Exit 0 pass, 1 findings, 2 usage or environment error.
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import json
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = Path("scripts/critical_tests.toml")
PYPROJECT = Path("pyproject.toml")
TEST_ROOT = Path("tests/unit")
TEST_FILE_PATTERNS = ("test_*.py", "*_test.py")
SOURCE_PREFIX = "hft_platform."
MIN_REASON_CHARS = 20
DEFAULT_WEIGHT_SECONDS = 0.4
EXIT_OK, EXIT_FINDINGS, EXIT_USAGE = 0, 1, 2
FILES_OPTION = "--critical-files-from"
SUMMARY_OPTION = "--critical-summary-to"
PLUGIN_MODULE = "scripts.critical_tests"
PYTEST_FLAGS = (
    "-q",
    "--tb=short",
    "--no-cov",
    "--timeout=10",
    "-p",
    "no:cacheprovider",
    "-p",
    "no:hypothesis",
    "-p",
    "no:faulthandler",
    "--dist",
    "worksteal",
)


class ManifestError(Exception):
    """The manifest cannot be read or has the wrong shape."""


@dataclass(frozen=True)
class Domain:
    name: str
    sources: tuple[str, ...]
    names: tuple[str, ...]
    dirs: tuple[str, ...]


@dataclass(frozen=True)
class Manifest:
    domains: tuple[Domain, ...]
    critical: tuple[str, ...]
    deferred: Mapping[str, str]
    weights: Mapping[str, float]


def _strings(table: Mapping[str, object], key: str, where: str) -> tuple[str, ...]:
    value = table.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ManifestError(f"{where}.{key} must be a list of non-empty strings")
    return tuple(value)


def _domain(name: str, table: object) -> Domain:
    if not isinstance(table, dict):
        raise ManifestError(f"domains.{name} must be a table")
    domain = Domain(
        name,
        _strings(table, "sources", f"domains.{name}"),
        _strings(table, "names", f"domains.{name}"),
        _strings(table, "dirs", f"domains.{name}"),
    )
    if not (domain.sources or domain.names or domain.dirs):
        raise ManifestError(f"domains.{name} needs at least one of sources, names, dirs")
    return domain


def _deferred(raw: object) -> dict[str, str]:
    if not isinstance(raw, list):
        raise ManifestError("[[deferred]] must be an array of tables")
    deferred: dict[str, str] = {}
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ManifestError(f"deferred[{index}] must be a table")
        reason = entry.get("reason")
        if not isinstance(reason, str) or len(reason.strip()) < MIN_REASON_CHARS:
            raise ManifestError(f"deferred[{index}] needs a reason of at least {MIN_REASON_CHARS} characters")
        for path in _strings(entry, "files", f"deferred[{index}]"):
            if path in deferred:
                raise ManifestError(f"{path} is deferred twice")
            deferred[path] = reason.strip()
    return deferred


def _weights(raw: object) -> dict[str, float]:
    if not isinstance(raw, dict):
        raise ManifestError("[weights] must be a table")
    weights: dict[str, float] = {}
    for path, seconds in raw.items():
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds <= 0:
            raise ManifestError(f"weights.{path} must be a positive number of seconds")
        weights[path] = float(seconds)
    return weights


def parse_manifest(raw: Mapping[str, object]) -> Manifest:
    raw_domains = raw.get("domains")
    if not isinstance(raw_domains, dict) or not raw_domains:
        raise ManifestError("[domains.<name>] tables are required")
    critical_table = raw.get("critical")
    if not isinstance(critical_table, dict):
        raise ManifestError("[critical] table is required")
    return Manifest(
        tuple(_domain(name, table) for name, table in raw_domains.items()),
        _strings(critical_table, "files", "critical"),
        _deferred(raw.get("deferred", [])),
        _weights(raw.get("weights", {})),
    )


def load_manifest(root: Path) -> Manifest:
    try:
        raw = tomllib.loads((root / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ManifestError(f"cannot read {MANIFEST}: {exc}") from exc
    return parse_manifest(raw)


def skipped_directories(root: Path) -> frozenset[str]:
    """Directory names pytest never recurses into (norecursedirs), so their tests are not in the unit run."""
    try:
        raw = tomllib.loads((root / PYPROJECT).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return frozenset()
    names = raw.get("tool", {}).get("pytest", {}).get("ini_options", {}).get("norecursedirs", [])
    return frozenset(name for name in names if isinstance(name, str) and not any(c in name for c in "*?["))


def test_files(root: Path) -> list[str]:
    skipped = skipped_directories(root)
    found = set()
    for pattern in TEST_FILE_PATTERNS:
        for path in (root / TEST_ROOT).rglob(pattern):
            parts = path.relative_to(root / TEST_ROOT).parts[:-1]
            if "__pycache__" not in parts and not skipped.intersection(parts):
                found.add(path.relative_to(root).as_posix())
    return sorted(found)


def source_references(source: str) -> set[str]:
    """Dotted names under hft_platform that a test file imports or names in a string such as a patch target."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module)
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.add(node.value)
    return {name for name in found if name.startswith(SOURCE_PREFIX)}


def _within(reference: str, package: str) -> bool:
    return reference == package or reference.startswith(package + ".")


def domain_evidence(path: str, references: Iterable[str], domain: Domain) -> list[str]:
    evidence = [f"imports {ref}" for ref in sorted(references) if any(_within(ref, pkg) for pkg in domain.sources)][:1]
    name = Path(path).name
    evidence += [f"name matches {pattern}" for pattern in domain.names if fnmatch.fnmatchcase(name, pattern)][:1]
    evidence += [f"under {prefix}" for prefix in domain.dirs if path.startswith(prefix.rstrip("/") + "/")][:1]
    return evidence


def classify_domains(
    root: Path, manifest: Manifest, files: Sequence[str]
) -> tuple[dict[str, dict[str, list[str]]], list[str]]:
    """Per test file, the domains it belongs to with the evidence, plus the files that could not be parsed."""
    membership: dict[str, dict[str, list[str]]] = {}
    unreadable: list[str] = []
    for path in files:
        try:
            references = source_references((root / path).read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeDecodeError, ValueError) as exc:
            unreadable.append(f"{path}: cannot parse ({type(exc).__name__})")
            continue
        found = {d.name: ev for d in manifest.domains if (ev := domain_evidence(path, references, d))}
        if found:
            membership[path] = found
    return membership, unreadable


def problems(root: Path, manifest: Manifest) -> list[str]:
    known = set(test_files(root))
    critical = set(manifest.critical)
    found: list[str] = []
    if not manifest.critical:
        found.append("[critical].files is empty: the fast job would test nothing")
    if len(critical) != len(manifest.critical):
        found.append("[critical].files lists a file twice")
    found += [f"{path}: critical file is not a unit test file pytest collects" for path in sorted(critical - known)]
    found += [
        f"{path}: deferred file is not a unit test file pytest collects"
        for path in sorted(set(manifest.deferred) - known)
    ]
    found += [f"{path}: both critical and deferred" for path in sorted(critical & set(manifest.deferred))]
    found += [f"weights.{path}: not a critical file" for path in sorted(set(manifest.weights) - critical)]
    membership, unreadable = classify_domains(root, manifest, sorted(known))
    found += unreadable
    found += [
        f"{path}: deferred but in no domain; delete the entry"
        for path in sorted(set(manifest.deferred) & known)
        if path not in membership
    ]
    classified = critical | set(manifest.deferred)
    unclassified = sorted(path for path in membership if path not in classified)
    for path in unclassified:
        evidence = "; ".join(f"{name}: {', '.join(ev)}" for name, ev in sorted(membership[path].items()))
        found.append(f"{path}: in a money-safety domain ({evidence}) but neither critical nor deferred")
    if unclassified:
        found.append(
            f"add each file above to [critical].files in {MANIFEST}, or to a [[deferred]] entry with a reason; "
            "deferring a file leaves it out of the fast job"
        )
    return found


def shard_files(files: Sequence[str], weights: Mapping[str, float], count: int) -> list[list[str]]:
    """Heaviest file first to the lightest shard; deterministic for a given file list."""
    if count < 1:
        raise ValueError("shard count must be at least 1")
    shards: list[list[str]] = [[] for _ in range(count)]
    loads = [0.0] * count
    for path in sorted(files, key=lambda name: (-weights.get(name, DEFAULT_WEIGHT_SECONDS), name)):
        target = min(range(count), key=lambda index: (loads[index], index))
        shards[target].append(path)
        loads[target] += weights.get(path, DEFAULT_WEIGHT_SECONDS)
    return [sorted(shard) for shard in shards]


def parse_shard(text: str) -> tuple[int, int]:
    try:
        index_text, count_text = text.split("/")
        index, count = int(index_text), int(count_text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("--shard must look like I/N, for example 1/4") from exc
    if count < 1 or not 1 <= index <= count:
        raise argparse.ArgumentTypeError("--shard I/N needs 1 <= I <= N")
    return index, count


def select_shard(root: Path, manifest: Manifest, index: int, count: int) -> list[str]:
    listed = shard_files(manifest.critical, manifest.weights, count)[index - 1]
    missing = [path for path in listed if not (root / path).is_file()]
    if missing:
        raise ManifestError(f"critical files missing on disk: {', '.join(missing[:5])}")
    if not listed:
        raise ManifestError(f"shard {index}/{count} is empty")
    return listed


@dataclass(frozen=True)
class Outcomes:
    tests: int
    passed: int
    ran: frozenset[str]


def read_outcomes(text: str) -> Outcomes:
    """The summary the plugin wrote: tests seen, tests passed and the files in which a test body ran."""
    raw = json.loads(text)
    return Outcomes(int(raw["tests"]), int(raw["passed"]), frozenset(raw["ran"]))


def files_without_tests(files: Sequence[str], ran: frozenset[str]) -> list[str]:
    """Listed files that ran no test: a critical file that is skipped or collects nothing protects nothing."""
    return [path for path in files if path not in ran]


Runner = Callable[[Sequence[str]], int]


def build_pytest_command(files_list: Path, summary_path: Path, workers: str) -> list[str]:
    return [
        sys.executable,
        "-m",
        "pytest",
        *PYTEST_FLAGS,
        "-n",
        workers,
        "-p",
        PLUGIN_MODULE,
        f"{FILES_OPTION}={files_list}",
        f"{SUMMARY_OPTION}={summary_path}",
        TEST_ROOT.as_posix(),
    ]


def run_shard(files: Sequence[str], workers: str, runner: Runner, scratch: Path) -> tuple[int, str]:
    files_list = scratch / "critical_files.txt"
    files_list.write_text("\n".join(files) + "\n", encoding="utf-8")
    summary_path = scratch / "summary.json"
    code = runner(build_pytest_command(files_list, summary_path, workers))
    if code != 0:
        return code, f"pytest exited {code}"
    try:
        totals = read_outcomes(summary_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return EXIT_FINDINGS, f"no readable run summary ({type(exc).__name__}): the run cannot be trusted"
    if totals.tests == 0 or totals.passed == 0:
        return EXIT_FINDINGS, f"{totals.tests} tests collected and {totals.passed} passed: zero is a failure"
    idle = files_without_tests(files, totals.ran)
    if idle:
        return EXIT_FINDINGS, f"{len(idle)} critical files ran no test (skipped or empty): {', '.join(idle[:5])}"
    return EXIT_OK, f"{totals.passed} passed of {totals.tests} collected"


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(FILES_OPTION, default=None, help="collect only the test files listed in this file, one per line")
    parser.addoption(
        SUMMARY_OPTION, default=None, help="write the tests seen, passed and the files that ran to this JSON file"
    )


class _Recorder:
    def __init__(self) -> None:
        self.tests = 0
        self.passed = 0
        self.ran: set[str] = set()

    def record(self, report: pytest.TestReport) -> None:
        if report.when == "call":
            self.tests += 1
            self.ran.add(report.nodeid.split("::", 1)[0])
            self.passed += report.passed and not hasattr(report, "wasxfail")
        elif report.when == "setup" and (report.failed or report.skipped):
            self.tests += 1


_RECORDER = _Recorder()


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    _RECORDER.record(report)


def pytest_sessionfinish(session: pytest.Session) -> None:
    path = session.config.getoption(SUMMARY_OPTION)
    if path and not hasattr(session.config, "workerinput"):
        summary = {"tests": _RECORDER.tests, "passed": _RECORDER.passed, "ran": sorted(_RECORDER.ran)}
        Path(path).write_text(json.dumps(summary), encoding="utf-8")


class _Selection:
    """The listed files and every directory above one, as resolved paths; anything else is not collected."""

    def __init__(self, root: Path, listing: Path) -> None:
        names = [line.strip() for line in listing.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.files = frozenset(str((root / name).resolve()) for name in names)
        self.directories = frozenset(
            str(parent)
            for name in self.files
            for parent in Path(name).parents
            if root in parent.parents or parent == root
        )

    def ignores(self, path: Path) -> bool:
        text = str(path)
        if path.is_dir():
            return text not in self.directories
        return text not in self.files


_SELECTION_KEY = pytest.StashKey[_Selection]()


def pytest_configure(config: pytest.Config) -> None:
    listing = config.getoption(FILES_OPTION)
    if listing:
        config.stash[_SELECTION_KEY] = _Selection(config.rootpath.resolve(), Path(listing))


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    selection = config.stash.get(_SELECTION_KEY, None)
    return None if selection is None else selection.ignores(collection_path)


def _subprocess_runner(command: Sequence[str]) -> int:
    return subprocess.run(command, cwd=ROOT, check=False).returncode


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], prog="critical_tests.py")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="fail when a domain test file is unclassified or the manifest is inconsistent")
    for name, help_text in (("select", "print the files of a shard"), ("run", "run a shard and fail closed")):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("--shard", type=parse_shard, default=(1, 1), metavar="I/N")
        if name == "run":
            command.add_argument("--workers", default="auto", help="pytest-xdist worker count (default: auto)")
    return parser


def _check(manifest: Manifest) -> int:
    issues = problems(ROOT, manifest)
    for issue in issues:
        print(issue)
    if issues:
        return EXIT_FINDINGS
    print(f"OK: {len(manifest.critical)} critical files, {len(manifest.deferred)} deferred")
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        manifest = load_manifest(ROOT)
        if args.command == "check":
            return _check(manifest)
        index, count = args.shard
        files = select_shard(ROOT, manifest, index, count)
    except ManifestError as exc:
        print(f"critical_tests: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if args.command == "select":
        print("\n".join(files))
        return EXIT_OK
    with tempfile.TemporaryDirectory() as scratch:
        code, message = run_shard(files, args.workers, _subprocess_runner, Path(scratch))
    print(f"critical_tests: shard {index}/{count}: {message}", file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
