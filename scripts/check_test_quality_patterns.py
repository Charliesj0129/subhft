"""Detect narrow, high-signal weak test assertion patterns."""

from __future__ import annotations

import argparse
import ast
import json
import sys
from pathlib import Path

TEST_FUNCTION_NODE_TYPES = (ast.FunctionDef, ast.AsyncFunctionDef)
FIXED_SLEEP_BASELINE = Path("scripts/fixed_sleep_baseline.json")
REGISTRY_CLASS = "MetricsRegistry"
REGISTRY_HELPER = Path("tests/metrics_registry.py")
REGISTRY_BYPASS = (
    "the test builds or swaps MetricsRegistry itself. Building one unregisters the collectors of the one before, so "
    "putting the old one back leaves a registry nobody exports and a later test fails. Use new_metrics(), "
    "reset_metrics() or stand_in_metrics(fake) from tests.metrics_registry"
)


def _is_collectable_test_function(node: ast.AST) -> bool:
    return isinstance(node, TEST_FUNCTION_NODE_TYPES) and node.name.startswith("test_")


def _is_collectable_test_class(node: ast.AST) -> bool:
    return isinstance(node, ast.ClassDef) and node.name.startswith("Test")


def _iter_collectable_test_nodes(tree: ast.Module):
    for node in tree.body:
        if _is_collectable_test_function(node):
            yield node
            continue

        if not _is_collectable_test_class(node):
            continue

        for child in node.body:
            if _is_collectable_test_function(child):
                yield child


def _same_ast(left: ast.AST, right: ast.AST) -> bool:
    return ast.dump(left, include_attributes=False) == ast.dump(right, include_attributes=False)


def _is_none_expr(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _is_tautological_or_assert(expr: ast.AST) -> bool:
    if not isinstance(expr, ast.BoolOp) or not isinstance(expr.op, ast.Or) or len(expr.values) != 2:
        return False

    left, right = expr.values
    if not isinstance(left, ast.Compare) or not isinstance(right, ast.Compare):
        return False
    if len(left.ops) != 1 or len(right.ops) != 1:
        return False
    if len(left.comparators) != 1 or len(right.comparators) != 1:
        return False
    if not _same_ast(left.left, right.left):
        return False
    if not _same_ast(left.comparators[0], right.comparators[0]):
        return False

    op_pair = (type(left.ops[0]), type(right.ops[0]))
    if op_pair in ((ast.Is, ast.IsNot), (ast.IsNot, ast.Is)):
        return _is_none_expr(left.comparators[0]) and _is_none_expr(right.comparators[0])
    if op_pair in ((ast.Eq, ast.NotEq), (ast.NotEq, ast.Eq)):
        return True
    return False


def _is_blanket_except_pass(handler: ast.ExceptHandler) -> bool:
    if not isinstance(handler.type, ast.Name) or handler.type.id != "Exception":
        return False
    return len(handler.body) == 1 and isinstance(handler.body[0], ast.Pass)


def _threading_names(tree: ast.Module) -> tuple[set[str], set[str]]:
    """Names bound to the ``threading`` module and to ``threading.Event`` anywhere in *tree*."""
    modules: set[str] = set()
    event_classes: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update((alias.asname or alias.name) for alias in node.names if alias.name == "threading")
        elif isinstance(node, ast.ImportFrom) and node.module == "threading":
            event_classes.update((alias.asname or alias.name) for alias in node.names if alias.name == "Event")
    return modules, event_classes


def _is_threading_event_call(node: ast.AST, modules: set[str], event_classes: set[str]) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in event_classes
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "Event"
        and isinstance(func.value, ast.Name)
        and func.value.id in modules
    )


def _has_wait_timeout(call: ast.Call) -> bool:
    values = [*call.args, *(kw.value for kw in call.keywords if kw.arg == "timeout")]
    return any(not _is_none_expr(value) for value in values)


def _collect_anonymous_event_waits(py_file: Path, tree: ast.Module) -> list[str]:
    """Flag ``threading.Event().wait(timeout)``: an Event nobody holds can never be set, so it is a sleep."""
    modules, event_classes = _threading_names(tree)
    if not modules and not event_classes:
        return []
    violations: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "wait"
            and _is_threading_event_call(node.func.value, modules, event_classes)
            and _has_wait_timeout(node)
        ):
            violations.append(
                f"  {py_file}:{node.lineno} anonymous Event wait is a wall-clock sleep ('{ast.unparse(node)}')"
            )
    return violations


def _is_metrics_registry(node: ast.AST) -> bool:
    return (isinstance(node, ast.Name) and node.id == REGISTRY_CLASS) or (
        isinstance(node, ast.Attribute) and node.attr == REGISTRY_CLASS
    )


def _collect_metrics_registry_bypasses(py_file: Path, tree: ast.Module) -> list[str]:
    """Flag every way to build or swap the metrics registry other than tests/metrics_registry.py."""
    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            swapped = any(
                isinstance(target, ast.Attribute) and target.attr == "_instance" and _is_metrics_registry(target.value)
                for target in targets
            )
        elif isinstance(node, ast.Call):
            names = [arg.value for arg in node.args[:2] if isinstance(arg, ast.Constant) and isinstance(arg.value, str)]
            swapped = (
                _is_metrics_registry(node.func)
                or any(name.endswith(f"{REGISTRY_CLASS}._instance") for name in names)
                or (bool(node.args) and _is_metrics_registry(node.args[0]) and "_instance" in names)
            )
        else:
            continue
        if swapped:
            lines.add(node.lineno)
    return [f"  {py_file}:{line} {REGISTRY_BYPASS}" for line in sorted(lines)]


def _collect_violations(py_file: Path, node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    violations: list[str] = []
    for child in ast.walk(node):
        if isinstance(child, ast.Assert) and _is_tautological_or_assert(child.test):
            violations.append(
                f"  {py_file}:{child.lineno} {node.name}: tautological assertion ('{ast.unparse(child.test)}')"
            )
        if isinstance(child, ast.Try):
            for handler in child.handlers:
                if _is_blanket_except_pass(handler):
                    violations.append(f"  {py_file}:{handler.lineno} {node.name}: blanket 'except Exception: pass'")
    return violations


def _positive_constant(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and node.value > 0


def _child_nodes_outside_loops(node: ast.AST) -> list[ast.AST]:
    found: list[ast.AST] = []
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.While, ast.For, ast.AsyncFor, ast.Lambda, *TEST_FUNCTION_NODE_TYPES)):
            continue
        found.append(child)
        found.extend(_child_nodes_outside_loops(child))
    return found


def fixed_sleeps_before_an_assert(tree: ast.Module) -> list[int]:
    """Lines where a test sleeps a fixed time and then asserts: on a loaded host the time is too short.

    A sleep in a polling loop is left out, and so is one in a nested function or a lambda, which plays the slow side.
    """
    lines: list[int] = []
    for test in _iter_collectable_test_nodes(tree):
        nodes = _child_nodes_outside_loops(test)
        last_assert = max((node.lineno for node in ast.walk(test) if isinstance(node, ast.Assert)), default=0)
        lines.extend(
            node.lineno
            for node in nodes
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "sleep"
            and len(node.args) == 1
            and _positive_constant(node.args[0])
            and node.lineno < last_assert
        )
    return sorted(lines)


def _collect_new_fixed_sleeps(tests_dir: Path, update: bool) -> list[str]:
    current: dict[str, list[int]] = {}
    for py_file in sorted(tests_dir.rglob("test*.py")):
        text = py_file.read_text(encoding="utf-8")
        lines = fixed_sleeps_before_an_assert(ast.parse(text)) if "sleep(" in text else []
        if lines:
            current[py_file.as_posix()] = lines
    if update:
        counts = {name: len(lines) for name, lines in current.items()}
        FIXED_SLEEP_BASELINE.write_text(json.dumps(counts, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        return []
    allowed = json.loads(FIXED_SLEEP_BASELINE.read_text(encoding="utf-8")) if FIXED_SLEEP_BASELINE.exists() else {}
    return [
        f"  {name}:{','.join(map(str, lines))} {len(lines)} fixed sleep(s) before an assert, "
        f"{allowed.get(name, 0)} allowed; wait for the condition in a loop with a long deadline"
        for name, lines in current.items()
        if len(lines) > allowed.get(name, 0)
    ]


def main(update_baseline: bool = False) -> int:
    tests_dir = Path("tests")
    if not tests_dir.is_dir():
        print("tests/ directory not found")
        return 0

    violations: list[str] = []

    for py_file in sorted(tests_dir.rglob("test*.py")):
        if ".claude/worktrees/" in str(py_file):
            continue
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for node in _iter_collectable_test_nodes(tree):
            violations.extend(_collect_violations(py_file, node))
        violations.extend(_collect_anonymous_event_waits(py_file, tree))

    for py_file in sorted(set(tests_dir.rglob("*.py")) - {REGISTRY_HELPER}):
        text = py_file.read_text(encoding="utf-8")
        if REGISTRY_CLASS in text:
            violations.extend(_collect_metrics_registry_bypasses(py_file, ast.parse(text)))

    violations.extend(_collect_new_fixed_sleeps(tests_dir, update_baseline))

    if violations:
        print("Weak test quality patterns found:")
        for line in violations:
            print(line)
        print("\nReplace tautologies and blanket swallow blocks with assertions that prove a concrete postcondition.")
        print("Replace an anonymous 'threading.Event().wait(timeout)' sleep with a named Event the other thread sets.")
        return 1

    print("No weak test quality patterns found.")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Detect weak test assertion patterns. Exit 0 pass, 1 findings, 2 usage."
    )
    parser.add_argument("--update-baseline", action="store_true", help="lower the counts of fixed sleeps")
    sys.exit(main(parser.parse_args().update_baseline))
