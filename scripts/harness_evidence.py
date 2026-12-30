"""Evidence for a repaired test, which the judge leaves unverified without it.

A change of tests only cannot fail without the change, so nothing shows that the repaired test still catches errors. Here
the program plants errors in the product: small changes of the lines that the old test runs, chosen by a hash and not by the
author. The proof holds when, for every test the change touches,

  - the new test fails with every one of these errors that the old test fails with, and at least three times by an assertion;
  - the old test trips over a named disturbance and the new one stands it;
  - what the old test wrote down is still there: its assertions under no new condition, its `raises` blocks, literal values,
    decorators and parameters, and its steps in their order; and it has no new way out: no `return`, skip, loop or second try, no more errors swallowed;
  - everything else in the file is as it was.

The lines this proves leave the findings of the judge and stand among what was covered. Nothing here makes a verdict better in
any other way: a wrong stays a wrong, a line without evidence stays, and evidence that fails is named.

The evidence is a JSON file whose SHA-256 stands in an approved condition ("evidence: <sha256>"), so the approval covers it:

  {"disturbances": [{"test": id, "plugin": source of a pytest plugin}]}

Not shown by it: that the disturbance is fair, since its author picks it, and that errors of a kind the program does not plant
are still caught, timing above all. A new test gets nothing here, because there is no old one to compare it with.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from scripts import harness_submit as submit

LEAST_FAULTS = 3
MOST_FAULTS = 60
RUN_S = 120.0
UNFAILING = "{} does not fail without the change"
PLUGIN = "evidence_plugin"
TRACED = "evidence_lines.json"
ASSERTED = re.compile(r"^(?:AssertionError|assert\b|Failed: DID NOT )")
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
LOOPS = (ast.For, ast.AsyncFor, ast.While)
HOLDING = (*FUNCTIONS, ast.If, ast.For, ast.AsyncFor, ast.While, ast.Match, ast.ExceptHandler, ast.IfExp, ast.Lambda)
WAYS_OUT = {"suppress", "skip", "skipif", "importorskip", "xfail", "flaky", "exit"}


TRACER = f"""import json, sys
from pathlib import Path

ROOT = Path.cwd().resolve()
PRODUCT = tuple(str(ROOT / name) + "/" for name in ("src", "scripts"))
SEEN = set()
WATCH = sys.monitoring


def _line(code, line):
    if code.co_filename.startswith(PRODUCT):
        SEEN.add((str(Path(code.co_filename).relative_to(ROOT)), line))
    return WATCH.DISABLE


def pytest_collection_finish():
    WATCH.use_tool_id(4, "evidence")
    WATCH.register_callback(4, WATCH.events.LINE, _line)
    WATCH.set_events(4, WATCH.events.LINE)


def pytest_unconfigure():
    WATCH.set_events(4, 0)
    (ROOT / {TRACED!r}).write_text(json.dumps(sorted(SEEN)))
"""
SWAPS: Mapping[type, tuple[type, ...]] = {
    ast.Lt: (ast.LtE, ast.GtE),
    ast.LtE: (ast.Lt, ast.Gt),
    ast.Gt: (ast.GtE, ast.LtE),
    ast.GtE: (ast.Gt, ast.Lt),
    ast.Eq: (ast.NotEq,),
    ast.NotEq: (ast.Eq,),
    ast.Is: (ast.IsNot,),
    ast.IsNot: (ast.Is,),
    ast.In: (ast.NotIn,),
    ast.NotIn: (ast.In,),
    ast.Add: (ast.Sub,),
    ast.Sub: (ast.Add,),
    ast.Mult: (ast.Add,),
    ast.Div: (ast.Mult,),
    ast.FloorDiv: (ast.Mult,),
    ast.Mod: (ast.Mult,),
    ast.And: (ast.Or,),
    ast.Or: (ast.And,),
}


class NotShown(Exception):
    """Why a piece of evidence does not prove its line."""


@dataclass(frozen=True)
class Error:
    """One small change of a product file: the bytes from `start` to `end` give way to `new`."""

    path: str
    line: int
    start: int
    end: int
    new: str


def read(path: Path, conditions: Sequence[str]) -> Mapping[str, Any]:
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if not any(re.search(rf"\bevidence: {digest}\b", text) for text in conditions):
        raise NotShown("no approved condition names this evidence file by its SHA-256")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise NotShown("the evidence file is no JSON object")
    return data


def _forget(path: Path) -> None:
    """Python takes a compiled file for current when size and second match, and most planted errors have both."""
    for compiled in (path.parent / "__pycache__").glob(f"{path.stem}.*.pyc"):
        compiled.unlink()


@contextmanager
def planted(tree: Path, error: Error) -> Iterator[None]:
    """The error in a file of the tree while the block runs."""
    path = tree / error.path
    kept = path.read_bytes()
    path.write_bytes(kept[: error.start] + error.new.encode("utf-8") + kept[error.end :])
    _forget(path)
    try:
        yield
    finally:
        path.write_bytes(kept)
        _forget(path)


def _changes(node: ast.AST) -> Iterator[tuple[Any, str]]:
    """A part of a node and what it can read instead: a turned condition or sum, another value, a step left out.

    An error that shows only when a result is empty, or only when it is not, finds a test that lost one of its cases.
    """
    if isinstance(node, ast.Compare) and len(node.ops) == 1:
        for new in SWAPS.get(type(node.ops[0]), ()):
            yield node, f"({ast.unparse(ast.Compare(node.left, [new()], node.comparators))})"
    elif isinstance(node, ast.BinOp):
        for new in SWAPS.get(type(node.op), ()):
            yield node, f"({ast.unparse(ast.BinOp(node.left, new(), node.right))})"
    elif isinstance(node, ast.BoolOp):
        for new in SWAPS[type(node.op)]:
            yield node, f"({ast.unparse(ast.BoolOp(new(), node.values))})"
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        yield node, f"({ast.unparse(node.operand)})"
    elif isinstance(node, ast.Constant) and isinstance(node.value, (bool, int, float, str)):
        old = node.value
        yield node, repr(not old if isinstance(old, bool) else old + "x" if isinstance(old, str) else old + 1)
    elif isinstance(node, ast.Return) and node.value is not None:
        value = ast.unparse(node.value)
        yield from ((node.value, new) for new in ("None", f"({value}) or 1", f"({value}) and None"))
    elif isinstance(node, (ast.If, ast.While, ast.IfExp)) and not isinstance(node.test, (ast.Compare, ast.UnaryOp)):
        yield node.test, f"(not ({ast.unparse(node.test)}))"
    elif isinstance(node, (ast.Raise, ast.AugAssign)) or (
        isinstance(node, ast.Expr) and not isinstance(node.value, (ast.Constant, ast.Yield, ast.YieldFrom))
    ):
        yield node, "pass"


def errors_in(tree: Path, path: str, lines: set[int]) -> list[Error]:
    """Every small error the program can put into those lines of a file, inside functions only."""
    raw = (tree / path).read_bytes()
    starts = [0]
    for line in raw.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    found: list[Error] = []

    def at(line: int, column: int) -> int:
        return starts[line - 1] + column

    def take(node: ast.AST, inside: bool) -> None:
        if isinstance(node, ast.JoinedStr) or (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)):
            return
        if inside and getattr(node, "lineno", 0) in lines:
            for part, new in _changes(node):
                found.append(Error(path, part.lineno, at(part.lineno, part.col_offset), at(part.end_lineno, part.end_col_offset), new))
        for name, value in ast.iter_fields(node):
            if name in ("decorator_list", "args", "returns", "annotation") and isinstance(node, (*FUNCTIONS, ast.AnnAssign)):
                continue
            for child in value if isinstance(value, list) else [value]:
                if isinstance(child, ast.AST):
                    take(child, inside or isinstance(node, FUNCTIONS))

    take(ast.parse(raw), False)
    return found


def _parts(path: Path) -> tuple[dict[str, str], str]:
    """The test functions of a file by name, and all the rest of it, as syntax without line numbers."""
    tests: dict[str, str] = {}
    if not path.is_file():
        return tests, ""

    def take(node: ast.AST, prefix: str) -> None:
        for name, value in ast.iter_fields(node):
            if not isinstance(value, list):
                continue
            left = []
            for child in value:
                if isinstance(child, FUNCTIONS) and child.name.startswith("test"):
                    tests[prefix + child.name] = tests.get(prefix + child.name, "") + ast.dump(child)
                else:
                    if isinstance(child, ast.ClassDef):
                        take(child, f"{prefix}{child.name}::")
                    left.append(child)
            setattr(node, name, left)

    tree = ast.parse(path.read_text(encoding="utf-8"))
    take(tree, "")
    return tests, ast.dump(tree)


def _top(path: Path, name: str) -> ast.AST:
    """The test function that is given as `Class::test`, where the file defines it, not a namesake elsewhere."""
    found: ast.AST = ast.parse(path.read_text(encoding="utf-8"))
    for part in name.split("::"):
        body = getattr(found, "body", [])
        named = [n for n in body if isinstance(n, (*FUNCTIONS, ast.ClassDef)) and n.name == part]
        if not named:
            raise NotShown(f"{name} does not stand where its id says")
        found = named[-1]
    return found


def _called(node: ast.AST | None) -> str:
    if not isinstance(node, ast.Call):
        return ""
    return node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")


@dataclass(frozen=True)
class Written:
    """What a test function says, as syntax without line numbers."""

    asserts: Counter[str]
    always: Counter[str]
    """The assertions that no condition, loop or inner function holds."""
    values: Counter[str]
    marks: Counter[str]
    parameters: Counter[str]
    steps: tuple[str, ...]
    """Its assertions, and the calls that are a statement or give a name its value, by the name called, in their order."""
    ways_out: int
    """How often it can end early, be left out, go round, or swallow an error."""


def _literal(node: ast.AST) -> bool:
    if isinstance(node, ast.UnaryOp):
        return isinstance(node.operand, ast.Constant)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return all(map(_literal, node.elts))
    if isinstance(node, ast.Dict):
        return all(_literal(item) for item in (*filter(None, node.keys), *node.values))
    return isinstance(node, ast.Constant)


def _written(path: Path, name: str) -> Written:
    top = _top(path, name)
    asserts: Counter[str] = Counter()
    always: Counter[str] = Counter()
    values: Counter[str] = Counter()
    steps: list[str] = []
    ways_out = 0

    def take(node: ast.AST, held: bool, own: bool) -> None:
        nonlocal ways_out
        raising = isinstance(node, (ast.With, ast.AsyncWith)) and any(
            _called(item.context_expr) in ("raises", "warns") for item in node.items
        )
        if raising or isinstance(node, ast.Assert) or _called(node).startswith("assert"):
            asserts[ast.dump(node)] += 1
            always[ast.dump(node)] += not held
        step = getattr(node, "value", None) if isinstance(node, (ast.Expr, ast.Assign, ast.AnnAssign)) else None
        step = step.value if isinstance(step, ast.Await) else step
        if isinstance(node, ast.Assert) or _called(step):
            steps.append(ast.dump(node) if isinstance(node, ast.Assert) else _called(step))
        if _literal(node):
            values[ast.dump(node)] += 1
        word = node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")
        ways_out += isinstance(node, (*LOOPS, ast.ExceptHandler)) or word in WAYS_OUT
        ways_out += own and isinstance(node, ast.Return)
        for child in ast.iter_child_nodes(node):
            take(child, held or isinstance(node, HOLDING), own and not isinstance(node, (*FUNCTIONS, ast.Lambda)))

    for child in ast.iter_child_nodes(top):
        take(child, False, True)
    marks = Counter(map(ast.dump, getattr(top, "decorator_list", [])))
    given = getattr(top, "args", None)
    parameters = Counter(node.arg for node in ast.walk(given) if isinstance(node, ast.arg)) if given else Counter()
    return Written(asserts, always, values, marks, parameters, tuple(steps), ways_out)


def _still_written(old: Written, new: Written) -> None:
    for was, now, text in (
        (old.asserts, new.asserts, "an assertion of the old test is gone or reads differently"),
        (old.always, new.always, "an assertion of the old test now depends on a condition or a loop"),
        (old.values, new.values, "a value written in the old test is gone or reads differently"),
        (old.marks, new.marks, "a decorator of the old test is gone or reads differently"),
        (old.parameters, new.parameters, "a parameter of the old test is gone"),
    ):
        if was - now:
            raise NotShown(text)
    left = iter(new.steps)
    if not all(step in left for step in old.steps if step in new.steps):
        raise NotShown("the calls and assertions of the old test stand in another order")
    if new.ways_out > old.ways_out:
        raise NotShown("the new test can end early, be skipped, go round or swallow an error where the old one could not")


def _runs(tree: Path, test: str, settings: submit.Settings, *extra: str) -> submit.Run:
    from scripts import harness_submit

    return harness_submit.pytest_run(tree, [test], settings, *extra)


def _with_plugin(tree: Path, test: str, plugin: str, settings: submit.Settings) -> submit.Run:
    source = tree / f"{PLUGIN}.py"
    source.write_text(plugin, encoding="utf-8")
    try:
        return _runs(tree, test, settings, "-p", PLUGIN)
    finally:
        source.unlink()


def _errors(tree: Path, test: str, settings: submit.Settings) -> list[Error]:
    """Errors in the product lines the test runs: first in the files its module names, and within those by a hash."""
    log = tree / TRACED
    try:
        run = _with_plugin(tree, test, TRACER, settings)
        if run.code != 0 or not run.passed or not log.is_file():
            raise NotShown("the old test does not pass on a calm machine, so there is nothing to compare")
        lines: dict[str, set[int]] = {}
        for path, line in json.loads(log.read_text(encoding="utf-8")):
            lines.setdefault(path, set()).add(line)
    finally:
        log.unlink(missing_ok=True)
    text = (tree / test.partition("::")[0]).read_text(encoding="utf-8")

    def rank(error: Error) -> tuple[bool, str]:
        key = f"{test} {error.path} {error.start} {error.new}"
        return Path(error.path).stem not in text, hashlib.sha256(key.encode()).hexdigest()

    return sorted((e for path in lines for e in errors_in(tree, path, lines[path])), key=rank)[:MOST_FAULTS]


def _as_sharp(trees: submit.Trees, test: str, settings: submit.Settings) -> str:
    """Every planted error that turns the old test red turns the new one red too.

    An unstable old test can fail by itself, so its red counts against the new one only when it comes twice.
    """

    def passes(tree: Path, error: Error) -> tuple[bool, bool]:
        with planted(tree, error):
            run = _runs(tree, test, settings)
        return run.code == 0 and bool(run.passed), any(ASSERTED.match(why) for why in run.failed.values())

    errors = _errors(trees.before, test, settings)
    caught = asserted = 0
    for error in errors:
        if passes(trees.before, error)[0]:
            continue
        missed, by_assertion = passes(trees.after, error)
        if missed and not passes(trees.before, error)[0]:
            raise NotShown(f"the old test catches an error that the new one misses: {error.path}:{error.line} {error.new}")
        caught += not missed
        asserted += by_assertion
    if asserted < LEAST_FAULTS:
        raise NotShown(f"only {asserted} of {len(errors)} planted errors make an assertion fail, {LEAST_FAULTS} are needed")
    return f"{caught} of {len(errors)} planted errors turn the old test red, and all of them the new one"


def _stands(trees: submit.Trees, test: str, plugin: str, settings: submit.Settings) -> None:
    """The old test trips over the disturbance and the new one does not."""
    old, new = (_with_plugin(tree, test, plugin, settings) for tree in (trees.before, trees.after))
    if old.code != 1 or not old.failed:
        raise NotShown("the old test does not trip over the disturbance")
    if new.code != 0 or new.failed or not new.passed:
        raise NotShown("the new test does not stand the disturbance")


def show_test(trees: submit.Trees, changed: Sequence[str], test: str, data: Mapping[str, Any], settings: Any) -> str:
    """A repaired test that passes without the change, because the change holds only tests."""
    if not all(path.startswith("tests/") for path in changed):
        raise NotShown("the change holds more than tests")
    path, _, name = test.partition("::")
    if "[" in name:
        raise NotShown("evidence is for a whole test function, not for one of its parameters")
    if name not in _parts(trees.before / path)[0]:
        raise NotShown("the test is new, so there is no old one to compare it with")
    _still_written(_written(trees.before / path, name), _written(trees.after / path, name))
    settings = replace(settings, timeout_s=min(settings.timeout_s, RUN_S))
    for disturbance in data["disturbances"]:
        if disturbance["test"] == test:
            _stands(trees, test, disturbance["plugin"], settings)
    return f"it stands what the old test tripped over; {_as_sharp(trees, test, settings)}"


def rewritten(trees: submit.Trees, path: str) -> list[str]:
    """What a changed test file no longer holds as it was: test functions by id, or the rest of the file."""
    old, rest = _parts(trees.before / path)
    new, new_rest = _parts(trees.after / path)
    touched = [f"{path}::{name}" for name in old if new.get(name) != old[name]]
    return touched + ([f"{path}: the part outside its tests"] if rest != new_rest else [])


def _untouched(trees: submit.Trees, path: str, shown: set[str]) -> str:
    if not path.startswith("tests/") or not path.endswith(".py") or Path(path).name == "conftest.py":
        raise NotShown("evidence covers test files only, and a conftest reaches every test")
    open_ones = [part for part in rewritten(trees, path) if part not in shown]
    if open_ones:
        raise NotShown(f"changed and not shown: {', '.join(open_ones[:3])}")
    return "every test that changed has its own evidence, the rest is as it was"


def _try(result: submit.Judgement, subject: str, show: Any, *args: Any) -> bool:
    """Whether the evidence holds; whatever goes wrong here leaves the line of the judge as it was."""
    try:
        shown = show(*args)
    except NotShown as why:
        result.notes.append(f"evidence for {subject} does not hold: {why}")
    except (OSError, SyntaxError, KeyError, TypeError, ValueError, AttributeError) as why:
        result.notes.append(f"evidence for {subject} cannot be read: {why!r}")
    else:
        result.covered.append(f"evidence: {subject}: {shown}")
        return True
    return False


def weigh(
    result: submit.Judgement,
    trees: submit.Trees,
    changed: Sequence[str],
    guarded: Sequence[str],
    conditions: Sequence[str],
    proof: Path,
    settings: Any,
) -> list[str]:
    """Take every proven line out of the judgement, and give the judge-class files that are left without proof."""
    try:
        data = read(proof, conditions)
        named = list(dict.fromkeys(d["test"] for d in data.get("disturbances", [])))
    except (OSError, KeyError, TypeError, ValueError, NotShown) as why:
        result.notes.append(f"the evidence was not used: {why!r}")
        return list(guarded)
    shown = {test for test in named if _try(result, test, show_test, trees, changed, test, data, settings)}
    proven = {UNFAILING.format(test) for test in shown}
    result.findings = [finding for finding in result.findings if finding.text not in proven]
    return [path for path in guarded if not (shown and _try(result, path, _untouched, trees, path, shown))]
