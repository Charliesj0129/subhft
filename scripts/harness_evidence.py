"""Evidence for a repaired test, which the judge leaves unverified without it.

A change of tests only cannot fail without the change, so nothing shows that the repaired test still catches errors. Here
errors are planted instead. The proof holds when, for every test the change touches,

  - every assertion of the old test is still there, no new condition holds it, and the test has no new way out: no
    `return`, skip or second try, and no more errors swallowed than before;
  - the old test trips over a named disturbance and the new one stands it;
  - at least three different errors in the product each make an assertion of the new test fail;
  - everything else in the file is as it was.

The lines this proves leave the findings of the judge and stand among what was covered. Nothing here makes a verdict better in
any other way: a wrong stays a wrong, a line without evidence stays, and evidence that fails is named.

The evidence is a JSON file whose SHA-256 stands in an approved condition ("evidence: <sha256>"), so the approval covers it:

  {"faults": [{"test": id, "path": product file, "old": text, "new": text}, ...],
   "disturbances": [{"test": id, "plugin": source of a pytest plugin}]}

Not shown by it: that the planted errors are the ones that matter, and that the disturbance is fair, since their author picks
them. So a new test gets nothing here: there the picked errors were enough to accept two versions known to be wrong.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from scripts import harness_check as check

if TYPE_CHECKING:
    from scripts import harness_submit as submit

LEAST_FAULTS = 3
UNFAILING = "{} does not fail without the change"
PLUGIN = "evidence_disturbance"
ASSERTED = re.compile(r"^(?:AssertionError|assert\b|Failed: DID NOT )")
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
HOLDING = (*FUNCTIONS, ast.If, ast.For, ast.AsyncFor, ast.While, ast.Match, ast.ExceptHandler, ast.IfExp, ast.Lambda)
WAYS_OUT = {"suppress", "skip", "skipif", "importorskip", "xfail", "flaky", "exit"}


class NotShown(Exception):
    """Why a piece of evidence does not prove its line."""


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
def planted(tree: Path, error: Mapping[str, str]) -> Iterator[None]:
    """The error in a file of the tree while the block runs."""
    path = tree / error["path"]
    kept = path.read_bytes()
    text = kept.decode("utf-8")
    if error["old"] == error["new"] or text.count(error["old"]) != 1:
        raise NotShown(f"{error['path']} does not hold the text to change exactly once")
    path.write_text(text.replace(error["old"], error["new"]), encoding="utf-8")
    _forget(path)
    try:
        yield
    finally:
        path.write_bytes(kept)
        _forget(path)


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


def _tops(path: Path, name: str) -> list[ast.AST]:
    """The test function that is given as `Class::test`, once for every time the file defines it."""
    found: list[ast.AST] = [ast.parse(path.read_text(encoding="utf-8"))]
    for part in name.split("::"):
        kinds = (*FUNCTIONS, ast.ClassDef)
        found = [n for node in found for n in ast.walk(node) if isinstance(n, kinds) and n.name == part]
    return found


def _called(node: ast.AST) -> str:
    if not isinstance(node, ast.Call):
        return ""
    return node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")


def _asserts(path: Path, name: str) -> tuple[Counter[str], Counter[str]]:
    """The assertions of a test function as syntax: all of them, and those that no condition, loop or inner function holds.

    `pytest.raises` and the `assert_...` of a mock count too.
    """
    every: Counter[str] = Counter()
    always: Counter[str] = Counter()

    def take(node: ast.AST, held: bool) -> None:
        if isinstance(node, ast.Assert) or _called(node) == "raises" or _called(node).startswith("assert"):
            text = ast.dump(node.test if isinstance(node, ast.Assert) else node)
            every[text] += 1
            always[text] += not held
        for child in ast.iter_child_nodes(node):
            take(child, held or isinstance(node, HOLDING))

    for top in _tops(path, name):
        for child in ast.iter_child_nodes(top):
            take(child, False)
    return every, always


def _ways_out(path: Path, name: str) -> int:
    """How often a test function can end early, be left out, run again or swallow an error."""

    def count(node: ast.AST) -> int:
        named = node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")
        own = isinstance(node, (ast.ExceptHandler, ast.Return)) or named in WAYS_OUT
        return own + sum(count(child) for child in ast.iter_child_nodes(node) if not isinstance(child, FUNCTIONS))

    return sum(count(top) for top in _tops(path, name))


def _runs(tree: Path, test: str, settings: submit.Settings, *extra: str) -> submit.Run:
    from scripts import harness_submit

    return harness_submit.pytest_run(tree, [test], settings, *extra)


def _catches(tree: Path, test: str, fault: Mapping[str, str], settings: submit.Settings) -> bool:
    """Whether an assertion of the test fails with the fault. A crash is no catch: any test would see it."""
    with planted(tree, fault):
        run = _runs(tree, test, settings)
    if not run.complete or any("::" not in name for name in run.failed):
        raise NotShown(f"the fault in {fault['path']} breaks the run and not the behaviour")
    reasons = list(run.failed.values())
    if any(check.TEST_ENVIRONMENT.search(reason) for reason in reasons):
        raise NotShown(f"environment red with the fault in {fault['path']}")
    if reasons and not any(ASSERTED.match(reason) for reason in reasons):
        raise NotShown(f"with the fault in {fault['path']} the test crashes and no assertion fails")
    return run.code == 1 and bool(reasons)


def _stands(trees: submit.Trees, test: str, plugin: str, settings: submit.Settings) -> None:
    """The old test trips over the disturbance and the new one does not."""
    codes = []
    for tree in (trees.before, trees.after):
        source = tree / f"{PLUGIN}.py"
        source.write_text(plugin, encoding="utf-8")
        try:
            run = _runs(tree, test, settings, "-p", PLUGIN)
        finally:
            source.unlink()
        codes.append((run.code, bool(run.failed), bool(run.passed)))
    if codes[0][:2] != (1, True):
        raise NotShown("the old test does not trip over the disturbance")
    if codes[1] != (0, False, True):
        raise NotShown("the new test does not stand the disturbance")


def show_test(trees: submit.Trees, changed: Sequence[str], test: str, data: Mapping[str, Any], settings: Any) -> str:
    """A repaired test that passes without the change, because the change holds only tests."""
    if not all(path.startswith("tests/") for path in changed):
        raise NotShown("the change holds more than tests")
    path, _, name = test.partition("::")
    name = name.split("[")[0]
    if name not in _parts(trees.before / path)[0]:
        raise NotShown("the test is new, and errors that its author picks prove nothing for a new test")
    faults = [f for f in data.get("faults", []) if f["test"] == test]
    plugins = [d["plugin"] for d in data.get("disturbances", []) if d["test"] == test]
    if len({(f["path"], f["old"], f["new"]) for f in faults}) < LEAST_FAULTS:
        raise NotShown(f"fewer than {LEAST_FAULTS} different faults")
    if any(not f["path"].startswith(("src/", "scripts/")) for f in faults):
        raise NotShown("a fault outside src/ and scripts/")
    if not plugins:
        raise NotShown("no disturbance shows what was wrong with the old test")
    old, old_always = _asserts(trees.before / path, name)
    new, new_always = _asserts(trees.after / path, name)
    if old - new:
        raise NotShown("an assertion of the old test is gone or reads differently")
    if old_always - new_always:
        raise NotShown("an assertion of the old test now depends on a condition or a loop")
    if _ways_out(trees.after / path, name) > _ways_out(trees.before / path, name):
        raise NotShown("the new test can end early, be skipped, run again or swallow an error where the old one could not")
    for plugin in plugins:
        _stands(trees, test, plugin, settings)
    for fault in faults:
        if not _catches(trees.after, test, fault, settings):
            raise NotShown(f"the test passes with the fault in {fault['path']}")
    return f"{len(faults)} planted faults caught, and it stands what the old test tripped over"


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
        named = list(dict.fromkeys(f["test"] for f in data.get("faults", [])))
    except (OSError, KeyError, TypeError, ValueError, NotShown) as why:
        result.notes.append(f"the evidence was not used: {why!r}")
        return list(guarded)
    shown = {test for test in named if _try(result, test, show_test, trees, changed, test, data, settings)}
    proven = {UNFAILING.format(test) for test in shown}
    result.findings = [finding for finding in result.findings if finding.text not in proven]
    return [path for path in guarded if not (shown and _try(result, path, _untouched, trees, path, shown))]
