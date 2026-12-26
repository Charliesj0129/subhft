"""Run the safety-critical mutant inventory named in a versioned scope manifest.

Each mutant is applied in memory to one function listed in the manifest and
run against that target's tests in a fresh 'python -B' process. The source
tree is never written. The unmutated tests must pass first. Only a test that
fails in its call phase is a kill: timeouts, collection or fixture errors,
skips and a mutant that was never imported are reported, never counted. The
tests that killed something are then rerun without mutation; a kill by a test
that fails there becomes an error.

The unmutated run records which tests reach each statement in scope. A mutant
runs only the tests that reach its statement, since no other test can see it;
a statement no test reaches is a survivor.

Survivors are classified in a separate file as 'equivalent' or 'unkillable'
with a reason. A classified mutant that is killed, or a classified id that no
longer exists, makes the run fail so the file stays true.
"""

from __future__ import annotations

import argparse
import ast
import copy
import hashlib
import importlib.abc
import importlib.machinery
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import tomllib
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from types import CodeType, NoneType
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "scripts/roadmap/unit10_safety_mutants.toml"
CLASSIFIED = ROOT / "scripts/roadmap/unit10_safety_mutants_classified.toml"
KILLED_EXIT = 10
UNIMPORTED_EXIT = 11
TIMEOUT_EXIT = 12
MONITOR_TOOL = 4
CHILD_TIMEOUT_FLOOR_S = 120.0
OUTCOMES = ("killed", "survived", "timeout", "error", "unimported")

CMP_BOUNDARY: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Lt: ast.LtE,
    ast.LtE: ast.Lt,
    ast.Gt: ast.GtE,
    ast.GtE: ast.Gt,
}
CMP_NEGATE: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Lt: ast.GtE,
    ast.LtE: ast.Gt,
    ast.Gt: ast.LtE,
    ast.GtE: ast.Lt,
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
}
ARITH: dict[type[ast.operator], type[ast.operator]] = {
    ast.Add: ast.Sub,
    ast.Sub: ast.Add,
    ast.Mult: ast.FloorDiv,
    ast.FloorDiv: ast.Mult,
    ast.Div: ast.Mult,
    ast.Mod: ast.FloorDiv,
}
UNARY: dict[type[ast.unaryop], str] = {ast.Not: "BOOL_NOT_REMOVE", ast.USub: "UNARY_MINUS_REMOVE"}
CONSTANT: dict[type, str] = {bool: "CONST_BOOL", int: "CONST_INT"}

Site = tuple[str, Any, Any]
FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef
Reach = dict[str, dict[str, Any]]


def _say(text: str, *, error: bool = False) -> None:
    stream = sys.stderr if error else sys.stdout
    stream.write(text + "\n")
    stream.flush()


@dataclass(frozen=True)
class Target:
    """One manifest entry: a module, the functions in scope, and the tests that guard them.

    A function is a qualified name, or 'name @ start >> end' for the lines from
    the first one containing start to the next one containing end.
    """

    name: str
    module: str
    path: str
    functions: tuple[str, ...]
    tests: tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class Mutant:
    """One mutation, identified by a hash of what it changes, not by its line."""

    mutant_id: str
    target: str
    function: str
    ordinal: int
    operator: str
    line: int
    first_line: int
    last_line: int
    before: str
    after: str


@dataclass
class Manifest:
    """The parsed scope manifest."""

    version: int
    telemetry_roots: frozenset[str]
    telemetry_attrs: frozenset[str]
    targets: list[Target] = field(default_factory=list)


def load_manifest(path: Path = MANIFEST) -> Manifest:
    """Parse the manifest; an entry without functions or tests is a usage error."""
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    exclusions = data.get("telemetry", {})
    manifest = Manifest(
        version=int(data["version"]),
        telemetry_roots=frozenset(exclusions.get("roots", ())),
        telemetry_attrs=frozenset(exclusions.get("attrs", ())),
    )
    for name, entry in data["target"].items():
        if not entry.get("functions") or not entry.get("tests") or not entry.get("reason"):
            raise ValueError(f"target {name} needs functions, tests and a reason")
        manifest.targets.append(
            Target(
                name=name,
                module=entry["module"],
                path=entry["path"],
                functions=tuple(entry["functions"]),
                tests=tuple(entry["tests"]),
                reason=entry["reason"],
            )
        )
    return manifest


def _functions(tree: ast.Module) -> dict[str, FunctionNode]:
    found: dict[str, FunctionNode] = {}

    def visit(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found[prefix + node.name] = node
            elif isinstance(node, ast.ClassDef):
                visit(node.body, f"{prefix}{node.name}.")

    visit(tree.body, "")
    return found


def _call_chain(func: ast.expr) -> tuple[str | None, list[str]]:
    attrs: list[str] = []
    node = func
    while True:
        if isinstance(node, ast.Attribute):
            attrs.append(node.attr)
            node = node.value
        elif isinstance(node, ast.Call):
            node = node.func
        else:
            break
    return (node.id if isinstance(node, ast.Name) else None), attrs


def _is_telemetry(call: ast.Call, manifest: Manifest) -> bool:
    root, attrs = _call_chain(call.func)
    if root in manifest.telemetry_roots:
        return True
    return any(attr in manifest.telemetry_attrs for attr in attrs)


def _skipped_nodes(func: FunctionNode, manifest: Manifest) -> set[int]:
    skipped: set[int] = set()
    for node in ast.walk(func):
        inert = (
            (isinstance(node, ast.Call) and _is_telemetry(node, manifest))
            or isinstance(node, ast.JoinedStr)
            or (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant))
        )
        if inert:
            skipped.update(id(child) for child in ast.walk(node))
    return skipped


def _sites(func: FunctionNode, manifest: Manifest) -> Iterator[Site]:
    skipped = _skipped_nodes(func, manifest)
    for statement in func.body:
        for node in ast.walk(statement):
            if id(node) in skipped:
                continue
            yield from _node_sites(node, manifest)
            if isinstance(node, (ast.If, ast.While, ast.IfExp)):
                test = node.test
                negated = isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not)
                if not isinstance(test, ast.Compare) and not negated and id(test) not in skipped:
                    yield "COND_NEGATE", node, None


def _node_sites(node: ast.AST, manifest: Manifest) -> Iterator[Site]:
    if isinstance(node, ast.Compare):
        for index, op in enumerate(node.ops):
            if type(op) in CMP_BOUNDARY:
                yield "CMP_BOUNDARY", node, index
            if type(op) in CMP_NEGATE:
                yield "CMP_NEGATE", node, index
    elif isinstance(node, ast.BoolOp):
        yield "BOOL_OP_SWAP", node, None
    elif isinstance(node, (ast.BinOp, ast.AugAssign)) and type(node.op) in ARITH:
        yield "ARITH", node, None
    elif isinstance(node, ast.UnaryOp) and type(node.op) in UNARY:
        yield UNARY[type(node.op)], node, None
    elif isinstance(node, ast.Constant) and type(node.value) in CONSTANT:
        yield CONSTANT[type(node.value)], node, None
    elif isinstance(node, ast.stmt) and (operator := _statement_operator(node, manifest)):
        yield operator, node, None


def _statement_operator(node: ast.stmt, manifest: Manifest) -> str | None:
    if isinstance(node, ast.Raise):
        return "EXC_SWALLOW"
    if isinstance(node, ast.Return):
        covered = node.value is None or (
            isinstance(node.value, ast.Constant) and type(node.value.value) in (bool, NoneType)
        )
        return None if covered else "RETURN_VALUE"
    if isinstance(node, ast.Expr):
        call = node.value.value if isinstance(node.value, ast.Await) else node.value
        if isinstance(call, ast.Call) and not _is_telemetry(call, manifest):
            return "CALL_REMOVE"
    return None


def _apply(operator: str, node: Any, index: Any) -> ast.AST | None:
    """Mutate the node in place, or return the node that replaces it."""
    if operator == "CMP_BOUNDARY":
        node.ops[index] = CMP_BOUNDARY[type(node.ops[index])]()
    elif operator == "CMP_NEGATE":
        node.ops[index] = CMP_NEGATE[type(node.ops[index])]()
    elif operator in ("BOOL_NOT_REMOVE", "UNARY_MINUS_REMOVE"):
        return node.operand
    elif operator == "BOOL_OP_SWAP":
        node.op = ast.Or() if isinstance(node.op, ast.And) else ast.And()
    elif operator == "ARITH":
        node.op = ARITH[type(node.op)]()
    elif operator == "CONST_BOOL":
        node.value = not node.value
    elif operator == "CONST_INT":
        node.value = node.value + 1
    elif operator == "RETURN_VALUE":
        node.value = ast.Constant(value=None)
    elif operator in ("EXC_SWALLOW", "CALL_REMOVE"):
        return ast.Pass()
    elif operator == "COND_NEGATE":
        node.test = ast.UnaryOp(op=ast.Not(), operand=node.test)
    else:
        raise ValueError(f"unknown operator {operator}")
    return None


def _replace(scope: ast.AST, old: ast.AST, new: ast.AST) -> None:
    for parent in ast.walk(scope):
        for name, value in ast.iter_fields(parent):
            if value is old:
                setattr(parent, name, new)
                return
            if isinstance(value, list):
                for i, item in enumerate(value):
                    if item is old:
                        value[i] = new
                        return
    raise ValueError("mutation site has no parent")


def _render(node: ast.AST) -> str:
    text = ast.unparse(node).replace("\n", "; ")
    return text if len(text) <= 160 else text[:157] + "..."


def _site_text(operator: str, node: Any, index: Any) -> str:
    if operator in ("CMP_BOUNDARY", "CMP_NEGATE"):
        return f"{_render(node)}#{index}"
    if operator == "COND_NEGATE":
        return _render(node.test)
    return _render(node)


def _mutate_in(func: FunctionNode, ordinal: int, manifest: Manifest) -> tuple[str, str, int]:
    """Apply the ordinal-th site of func in place; returns (before, after, line)."""
    operator, node, index = list(_sites(func, manifest))[ordinal]
    before = _site_text(operator, node, index)
    line = getattr(node, "lineno", func.lineno)
    replacement = _apply(operator, node, index)
    if replacement is not None:
        _replace(func, node, replacement)
        return before, _render(replacement), line
    return before, _site_text(operator, node, index), line


def _statement_spans(func: FunctionNode) -> dict[int, tuple[int, int]]:
    """For each node of func, the lines of its innermost statement, nested blocks excluded."""
    spans: dict[int, tuple[int, int]] = {}

    def visit(statement: ast.stmt) -> None:
        own: list[ast.AST] = []
        pending: list[ast.AST] = [statement]
        while pending:
            node = pending.pop()
            own.append(node)
            for child_node in ast.iter_child_nodes(node):
                if isinstance(child_node, ast.stmt):
                    visit(child_node)
                else:
                    pending.append(child_node)
        ends = [getattr(n, "end_lineno", None) or 0 for n in own if n is not statement]
        compound = any(isinstance(n, ast.stmt) for n in ast.walk(statement) if n is not statement)
        last = max([statement.lineno, *ends]) if compound else (statement.end_lineno or statement.lineno)
        for node in own:
            spans[id(node)] = (statement.lineno, last)

    for statement in func.body:
        visit(statement)
    return spans


def _scope_lines(spec: str, functions: dict[str, FunctionNode], lines: list[str]) -> tuple[str, int, int]:
    """Resolve one manifest function entry to (qualified name, first line, last line)."""
    name, _, region = (part.strip() for part in spec.partition(" @ "))
    if name not in functions:
        raise ValueError(f"{name} not found")
    first, last = functions[name].lineno, functions[name].end_lineno or functions[name].lineno
    if not region:
        return name, first, last
    start_text, _, end_text = (part.strip() for part in region.partition(" >> "))
    starts = [n for n in range(first, last + 1) if start_text in lines[n - 1]]
    if not starts or not end_text:
        raise ValueError(f"{spec}: start not found or end missing")
    ends = [n for n in range(starts[0], last + 1) if end_text in lines[n - 1]]
    if not ends:
        raise ValueError(f"{spec}: end not found")
    return name, starts[0], ends[0]


def inventory(manifest: Manifest, target_names: frozenset[str] | None = None) -> list[Mutant]:
    """Every mutant of every manifest function, ids stable under edits elsewhere in the file."""
    mutants: list[Mutant] = []
    for target in manifest.targets:
        if target_names is not None and target.name not in target_names:
            continue
        source = (ROOT / target.path).read_text(encoding="utf-8")
        functions = _functions(ast.parse(source))
        regions: dict[str, list[tuple[int, int]]] = defaultdict(list)
        for spec in target.functions:
            name, start, end = _scope_lines(spec, functions, source.splitlines())
            regions[name].append((start, end))
        for function, wanted in regions.items():
            spans = _statement_spans(functions[function])
            seen: dict[str, int] = {}
            for ordinal, (operator, node, index) in enumerate(_sites(functions[function], manifest)):
                key = f"{operator}|{_site_text(operator, node, index)}"
                occurrence = seen.get(key, 0)
                seen[key] = occurrence + 1
                if not any(start <= node.lineno <= end for start, end in wanted):
                    continue
                digest = hashlib.sha256(f"{key}|{occurrence}".encode()).hexdigest()[:10]
                before, after, line = _mutate_in(copy.deepcopy(functions[function]), ordinal, manifest)
                mutants.append(
                    Mutant(
                        mutant_id=f"{target.name}:{function}:{operator}:{digest}",
                        target=target.name,
                        function=function,
                        ordinal=ordinal,
                        operator=operator,
                        line=line,
                        first_line=spans[id(node)][0],
                        last_line=spans[id(node)][1],
                        before=before,
                        after=after,
                    )
                )
    ids = [m.mutant_id for m in mutants]
    if len(ids) != len(set(ids)):
        raise ValueError("mutant ids are not unique")
    return mutants


class _MutantLoader(importlib.machinery.SourceFileLoader):
    """Loads the target module from the mutated tree and records that it did."""

    def __init__(self, fullname: str, path: str, code: Any) -> None:
        super().__init__(fullname, path)
        self._code = code
        self.used = False

    def get_code(self, fullname: str) -> Any:
        self.used = True
        return self._code


class _MutantFinder(importlib.abc.MetaPathFinder):
    """Routes one module name to the mutant loader."""

    def __init__(self, module: str, loader: _MutantLoader) -> None:
        self._module = module
        self.loader = loader

    def find_spec(self, fullname: str, path: Any, target: Any = None) -> Any:
        if fullname != self._module:
            return None
        return importlib.util.spec_from_file_location(fullname, self.loader.path, loader=self.loader)


class _ReachRecorder:
    """Records, per test, the in-scope lines executed while that test runs, on any thread."""

    def __init__(self, path: Path, lines: frozenset[int]) -> None:
        self._path = str(path)
        self._lines = lines
        self.current = ""
        self.hits: dict[str, set[int]] = defaultdict(set)

    def start(self) -> None:
        sys.monitoring.use_tool_id(MONITOR_TOOL, "safety-mutants")
        sys.monitoring.register_callback(MONITOR_TOOL, sys.monitoring.events.LINE, self._line)
        sys.monitoring.set_events(MONITOR_TOOL, sys.monitoring.events.LINE)

    def _line(self, code: CodeType, line: int) -> Any:
        if line not in self._lines or code.co_filename != self._path:
            return sys.monitoring.DISABLE
        self.hits[self.current].add(line)
        return None


class _Session:
    """Pytest plugin: selects the tests, keeps the verdict and, unless told not to, stops at the first call failure."""

    def __init__(
        self, selected: frozenset[str] | None, recorder: _ReachRecorder | None, *, stop_at_failure: bool = True
    ) -> None:
        self._stop_at_failure = stop_at_failure
        self._selected = selected
        self._recorder = recorder
        self._session: Any = None
        self.calls = 0
        self.killer = ""
        self.timed_out = False
        self.invalid = False
        self.failures: list[str] = []
        self.seconds: dict[str, float] = defaultdict(float)

    def pytest_sessionstart(self, session: Any) -> None:
        self._session = session

    def pytest_collection_modifyitems(self, items: list[Any]) -> None:
        if self._selected is not None:
            items[:] = [item for item in items if item.nodeid in self._selected]

    def pytest_runtest_logstart(self, nodeid: str) -> None:
        if self._recorder is not None:
            self._recorder.current = nodeid

    def pytest_collectreport(self, report: Any) -> None:
        self.invalid |= report.failed

    def pytest_runtest_logreport(self, report: Any) -> None:
        self.seconds[report.nodeid] += report.duration
        if report.failed:
            self.failures.append(report.nodeid)
        if report.when != "call":
            self.invalid |= report.failed
            return
        self.calls += not report.skipped
        if report.failed and re.search(r"Timeout \(?>", str(report.longrepr)):
            self.timed_out = True
        elif report.failed:
            self.killer = report.nodeid
        if self._stop_at_failure and (self.killer or (report.failed and self._recorder is not None)):
            self._session.shouldstop = "decided"


def _cache_yaml() -> None:
    """Parse each distinct YAML text once per process; every caller still gets its own copy.

    Most of the cost of building a RiskEngine in a test is parsing the same
    symbol file six times.
    """
    import yaml

    parse = yaml.safe_load
    parsed: dict[Any, Any] = {}

    def safe_load(stream: Any) -> Any:
        text = stream.read() if hasattr(stream, "read") else stream
        if not isinstance(text, (str, bytes)):
            return parse(text)
        if text not in parsed:
            parsed[text] = parse(text)
        return copy.deepcopy(parsed[text])

    yaml.safe_load = safe_load


def _pytest(tests: list[str], session: _Session) -> int:
    import pytest

    _cache_yaml()
    args = [*tests, "-q", "--no-cov", "-n", "0", "-p", "no:cacheprovider"]
    return int(pytest.main(args, plugins=[session]))


def reach_child(target_name: str, out: Path) -> int:
    """Run one target's tests unmutated and write which in-scope lines each test reaches."""
    manifest = load_manifest()
    target = next(t for t in manifest.targets if t.name == target_name)
    scope = frozenset(
        line
        for mutant in inventory(manifest, frozenset({target_name}))
        for line in range(mutant.first_line, mutant.last_line + 1)
    )
    recorder = _ReachRecorder(ROOT / target.path, scope)
    recorder.start()
    session = _Session(None, recorder)
    result = _pytest(list(target.tests), session)
    reach = {
        nodeid: {"lines": sorted(recorder.hits[nodeid]), "seconds": round(seconds, 4)}
        for nodeid, seconds in session.seconds.items()
        if recorder.hits.get(nodeid)
    }
    out.write_text(json.dumps(reach), encoding="utf-8")
    if session.failures or not session.calls:
        _say("failed: " + " ".join(session.failures))
        return 2
    return result


def verify_child(selection: Path) -> int:
    """Rerun the killing tests unmutated; print each one that fails."""
    nodeids = json.loads(selection.read_text(encoding="utf-8"))
    session = _Session(frozenset(nodeids), None, stop_at_failure=False)
    failed = set(nodeids)
    result = _pytest(sorted({nodeid.split("::")[0] for nodeid in nodeids}), session)
    failed -= set(session.seconds) - set(session.failures)
    _say("VERIFY " + json.dumps(sorted(failed)))
    return 2 if failed else result


def child(target_name: str, mutant_id: str, selection: Path) -> int:
    """Run the selected tests under one mutant; exit 10 only on a call-phase failure."""
    manifest = load_manifest()
    target = next(t for t in manifest.targets if t.name == target_name)
    mutant = next(m for m in inventory(manifest, frozenset({target_name})) if m.mutant_id == mutant_id)
    path = ROOT / target.path
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    _mutate_in(_functions(tree)[mutant.function], mutant.ordinal, manifest)
    code = compile(ast.fix_missing_locations(tree), str(path), "exec")
    loader = _MutantLoader(target.module, str(path), code)
    if target.module in sys.modules:
        return 2
    sys.meta_path.insert(0, _MutantFinder(target.module, loader))
    chosen = json.loads(selection.read_text(encoding="utf-8"))
    session = _Session(frozenset(chosen["tests"]), None)
    result = _pytest(chosen["files"], session)
    _say("KILLER " + session.killer)
    if not loader.used:
        return UNIMPORTED_EXIT
    if session.killer:
        return KILLED_EXIT
    if session.timed_out:
        return TIMEOUT_EXIT
    if session.invalid or not session.calls:
        return 2
    return result


def _spawn(args: list[str], timeout_s: float) -> tuple[str, float, str]:
    started = time.monotonic()
    env = {key: value for key, value in os.environ.items() if not key.startswith("HFT_")}
    try:
        result = subprocess.run(
            [sys.executable, "-B", str(Path(__file__).resolve()), *args],
            cwd=ROOT,
            env={**env, "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "timeout", time.monotonic() - started, ""
    outcome = {
        0: "survived",
        KILLED_EXIT: "killed",
        UNIMPORTED_EXIT: "unimported",
        TIMEOUT_EXIT: "timeout",
    }.get(result.returncode, "error")
    return outcome, time.monotonic() - started, result.stdout + result.stderr


def load_classified(path: Path = CLASSIFIED) -> dict[str, dict[str, str]]:
    """Survivor classifications keyed by mutant id; each needs a status and a reason."""
    if not path.exists():
        return {}
    data: dict[str, dict[str, str]] = tomllib.loads(path.read_text(encoding="utf-8")).get("mutant", {})
    for mutant_id, entry in data.items():
        if entry.get("status") not in ("equivalent", "unkillable") or not entry.get("reason"):
            raise ValueError(f"classification of {mutant_id} needs status equivalent|unkillable and a reason")
    return data


def summarize(results: list[dict[str, Any]], classified: dict[str, dict[str, str]]) -> dict[str, Any]:
    """Count outcomes; only a classified survivor or endless loop leaves the killable denominator."""
    counts = dict.fromkeys(OUTCOMES, 0)
    equivalent = unkillable = 0
    unclassified: list[str] = []
    stale: list[str] = []
    for row in results:
        counts[row["outcome"]] += 1
        status = classified.get(row["id"], {}).get("status")
        if row["outcome"] == "killed":
            if status:
                stale.append(row["id"])
        elif status and (row["outcome"] == "survived" or (row["outcome"], status) == ("timeout", "unkillable")):
            equivalent += status == "equivalent"
            unkillable += status == "unkillable"
        else:
            unclassified.append(row["id"])
    stale.extend(sorted(set(classified) - {row["id"] for row in results}))
    killable = len(results) - equivalent - unkillable
    return {
        "total": len(results),
        **counts,
        "equivalent": equivalent,
        "unkillable": unkillable,
        "killable": killable,
        "kill_rate_of_killable": round(counts["killed"] / killable, 6) if killable else 1.0,
        "unclassified_not_killed": unclassified,
        "stale_classifications": stale,
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the safety-critical mutant inventory.")
    parser.add_argument("--list", action="store_true", help="print the inventory and exit")
    parser.add_argument("--target", action="append", default=[], help="limit to this manifest target")
    parser.add_argument("--only", action="append", default=[], help="limit to mutant ids starting with this")
    parser.add_argument("--jobs", type=int, default=2, help="mutants run at once (default 2)")
    parser.add_argument("--out", type=Path, help="write per-mutant results as JSON lines here")
    parser.add_argument("--child", nargs=3, metavar=("TARGET", "MUTANT", "SELECTION"), help=argparse.SUPPRESS)
    parser.add_argument("--reach-child", nargs=2, metavar=("TARGET", "OUT"), help=argparse.SUPPRESS)
    parser.add_argument("--verify-child", metavar="SELECTION", help=argparse.SUPPRESS)
    return parser


def _selection(mutant: Mutant, reach: Reach) -> dict[str, list[str]]:
    """Tests that reach the mutated statement, cheapest file first."""
    lines = set(range(mutant.first_line, mutant.last_line + 1))
    tests = [nodeid for nodeid, entry in reach.items() if lines.intersection(entry["lines"])]
    cost: dict[str, float] = defaultdict(float)
    for nodeid in tests:
        cost[nodeid.split("::")[0]] += reach[nodeid]["seconds"]
    return {"tests": tests, "files": sorted(cost, key=lambda name: (cost[name], name))}


def _baselines(names: list[str], work: Path, jobs: int) -> dict[str, Reach] | None:
    def run(name: str) -> tuple[str, str, float, str]:
        return (name, *_spawn(["--reach-child", name, str(work / f"{name}.json")], 1800.0))

    reach: dict[str, Reach] = {}
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        for name, outcome, seconds, output in pool.map(run, names):
            _say(f"baseline {name}: {outcome} in {seconds:.1f}s")
            if outcome != "survived":
                _say(f"ERROR: unmutated tests of {name} did not pass\n{output[-4000:]}", error=True)
                return None
            reach[name] = json.loads((work / f"{name}.json").read_text(encoding="utf-8"))
    return reach


def _run_mutant(mutant: Mutant, reach: Reach, work: Path) -> dict[str, Any]:
    chosen = _selection(mutant, reach)
    row: dict[str, Any] = {
        "id": mutant.mutant_id,
        "target": mutant.target,
        "function": mutant.function,
        "operator": mutant.operator,
        "line": mutant.line,
        "before": mutant.before,
        "after": mutant.after,
        "reaching_tests": len(chosen["tests"]),
        "outcome": "survived",
        "seconds": 0.0,
        "killer": "",
    }
    if chosen["tests"]:
        selection = work / f"{hashlib.sha256(mutant.mutant_id.encode()).hexdigest()[:16]}.json"
        selection.write_text(json.dumps(chosen), encoding="utf-8")
        budget = CHILD_TIMEOUT_FLOOR_S + 4 * sum(reach[nodeid]["seconds"] for nodeid in chosen["tests"])
        outcome, seconds, output = _spawn(["--child", mutant.target, mutant.mutant_id, str(selection)], budget)
        row.update(outcome=outcome, seconds=round(seconds, 2))
        killer = re.search(r"^KILLER (.+)$", output, re.MULTILINE)
        if killer:
            row["killer"] = killer.group(1)
        if outcome not in ("killed", "survived"):
            row["tail"] = output[-2000:]
    _say(f"{row['outcome']}: {mutant.mutant_id} L{mutant.line} {mutant.before} -> {mutant.after}")
    return row


def _reject_unsound_kills(results: list[dict[str, Any]], work: Path) -> None:
    """Turn a kill into an error when its killing test also fails without the mutant."""
    killers = sorted({row["killer"] for row in results if row["outcome"] == "killed"})
    if not killers:
        return
    selection = work / "verify.json"
    selection.write_text(json.dumps(killers), encoding="utf-8")
    _, seconds, output = _spawn(["--verify-child", str(selection)], 1800.0)
    found = re.search(r"^VERIFY (.+)$", output, re.MULTILINE)
    failed = set(json.loads(found.group(1))) if found else set(killers)
    _say(f"verified {len(killers)} killing tests unmutated in {seconds:.1f}s, {len(failed)} failed")
    for row in results:
        if row["outcome"] == "killed" and row["killer"] in failed:
            row["outcome"] = "error"


def _run_all(mutants: list[Mutant], jobs: int) -> list[dict[str, Any]] | None:
    with tempfile.TemporaryDirectory(prefix="safety-mutants-") as directory:
        work = Path(directory)
        reach = _baselines(sorted({m.target for m in mutants}), work, jobs)
        if reach is None:
            return None
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            results = list(pool.map(lambda m: _run_mutant(m, reach[m.target], work), mutants))
        _reject_unsound_kills(results, work)
        return results


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.child:
        return child(args.child[0], args.child[1], Path(args.child[2]))
    if args.reach_child:
        return reach_child(args.reach_child[0], Path(args.reach_child[1]))
    if args.verify_child:
        return verify_child(Path(args.verify_child))
    started = time.monotonic()
    try:
        manifest = load_manifest()
        unknown = set(args.target) - {t.name for t in manifest.targets}
        if unknown:
            raise ValueError(f"unknown targets {sorted(unknown)}")
        mutants = inventory(manifest, frozenset(args.target) if args.target else None)
        classified = load_classified()
    except (ValueError, KeyError, OSError, tomllib.TOMLDecodeError) as exc:
        _say(f"ERROR: {exc}", error=True)
        return 2
    if args.only:
        mutants = [m for m in mutants if any(m.mutant_id.startswith(prefix) for prefix in args.only)]
    if args.list:
        for m in mutants:
            _say(f"{m.mutant_id}\tL{m.line}\t{m.before}\t->\t{m.after}")
        _say(f"total: {len(mutants)}", error=True)
        return 0
    if not mutants:
        _say("ERROR: empty mutant inventory", error=True)
        return 2
    results = _run_all(mutants, max(1, args.jobs))
    if results is None:
        return 2
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text("".join(json.dumps(row) + "\n" for row in results), encoding="utf-8")
    partial = bool(args.target or args.only)
    selected = {row["id"] for row in results}
    scoped = {k: v for k, v in classified.items() if k in selected or not partial}
    summary = summarize(results, scoped)
    summary["runtime_s"] = round(time.monotonic() - started, 1)
    summary["manifest_version"] = manifest.version
    _say(json.dumps(summary, indent=2))
    return int(bool(summary["unclassified_not_killed"] or summary["stale_classifications"]))


if __name__ == "__main__":
    raise SystemExit(main())
