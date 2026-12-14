"""Gate registry contract: every gate script is registered, reachable, and wired.

The agent docs used to carry this as prose ("run make check", "CI runs X"), and
it drifted: agent-docs-check sat in `make check` but never in CI. The registry
in scripts/gates.toml is now the single statement, and this test holds it true.
"""

import ast
import re
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = tomllib.loads((ROOT / "scripts/gates.toml").read_text())["gate"]
MAKEFILE = (ROOT / "Makefile").read_text()
CI = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
GATE_GLOBS = ("check_*.py", "*_guard.py", "*_gate.py", "*_scan.py")
WARN_ONLY_PHRASES = ("warn-only", "warn only", "non-blocking", "report mode", "report-only", "report only")
EXIT_CALL_NAMES = {"exit", "_exit", "quit", "SystemExit"}
MAKE_INVOCATION = re.compile(r"\bmake\b([^\n|;&>]*)")


def _make_recipe(target: str) -> str | None:
    m = re.search(rf"^{re.escape(target)}:[^\n]*\n((?:\t[^\n]*\n?)*)", MAKEFILE, re.MULTILINE)
    return None if m is None else m.group(0)


def test_every_gate_script_is_registered():
    on_disk = {str(p.relative_to(ROOT)) for g in GATE_GLOBS for p in (ROOT / "scripts").glob(g)}
    registered = {g["script"] for g in REGISTRY.values()}
    assert sorted(on_disk - registered) == []


@pytest.mark.parametrize("target", sorted(REGISTRY))
def test_registered_gate_has_a_make_target_that_reaches_its_script(target):
    recipe = _make_recipe(target)
    assert recipe is not None, f"make {target} does not exist"
    script = REGISTRY[target]["script"]
    # A target may reach its script through prerequisites (harness-check -> agent-docs-check).
    prereqs = _prerequisites(target)
    reached = script in recipe or any(script in (_make_recipe(p) or "") for p in prereqs)
    assert reached, f"make {target} never runs {script}"


def _ci_make_targets(workflow):
    """Registry gates use standalone make steps, sometimes with multiple targets."""
    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            command = step.get("run", "").strip()
            if re.fullmatch(r"make(?:[ \t]+[\w.-]+)+", command):
                yield from command.split()[1:]


def _prerequisites(target):
    recipe = _make_recipe(target)
    assert recipe is not None, f"make {target} does not exist"
    return recipe.splitlines()[0].partition(":")[2].partition("#")[0].split()


@pytest.mark.parametrize("target", sorted(t for t, g in REGISTRY.items() if g["ci"]))
def test_ci_gate_runs_in_the_ci_workflow(target):
    via = REGISTRY[target].get("via", target)
    if via != target:
        assert target in _prerequisites(via), f"make {via} does not depend on {target}"
    assert via in _ci_make_targets(CI), f"ci.yml never runs make {via}"


@pytest.mark.parametrize("target", sorted(t for t, g in REGISTRY.items() if not g["ci"]))
def test_local_only_gate_states_why_it_is_not_in_ci(target):
    assert REGISTRY[target].get("reason", "").strip()


@pytest.mark.parametrize("script", sorted({g["script"] for g in REGISTRY.values()}))
def test_gate_script_follows_the_cli_exit_contract(script):
    help_run = subprocess.run(
        [sys.executable, str(ROOT / script), "--help"], cwd=ROOT, capture_output=True, text=True, timeout=25
    )
    assert help_run.returncode == 0, help_run.stderr[-500:]
    bogus = subprocess.run(
        [sys.executable, str(ROOT / script), "--no-such-flag-xyz"], cwd=ROOT, capture_output=True, text=True, timeout=25
    )
    assert bogus.returncode == 2, (bogus.returncode, bogus.stdout[-300:], bogus.stderr[-300:])


@pytest.mark.parametrize("target", ["agent-docs-check", "suppressions-check", "p0-evidence-check"])
def test_same_named_file_cannot_skip_harness_gate(tmp_path, target):
    (tmp_path / target).touch()
    result = subprocess.run(
        ["make", "-n", "-f", str(ROOT / "Makefile"), target],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    assert REGISTRY[target]["script"] in result.stdout


@pytest.mark.parametrize("target", ["check", "ci"])
def test_local_checks_include_harness(target):
    assert "harness-check" in _prerequisites(target)


@pytest.mark.parametrize(
    "workflow",
    [
        "jobs:\n  test:\n    steps:\n      # - run: make harness-check\n      - run: echo ok",
        "jobs:\n  test:\n    steps:\n      - run: make harness-check-extra",
        "jobs:\n  test:\n    steps:\n      - run: echo make harness-check",
    ],
)
def test_ci_ignores_non_invocations(workflow):
    assert "harness-check" not in _ci_make_targets(yaml.safe_load(workflow))


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    return func.id if isinstance(func, ast.Name) else ""


def _is_zero(node: ast.expr | None) -> bool:
    return node is None or (isinstance(node, ast.Constant) and (node.value is None or node.value == 0))


def _own_nodes(func: ast.FunctionDef | ast.AsyncFunctionDef) -> Iterator[ast.AST]:
    stack: list[ast.AST] = list(func.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        yield node
        stack.extend(ast.iter_child_nodes(node))


def _is_main_guard(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.If)
        and isinstance(node.test, ast.Compare)
        and isinstance(node.test.left, ast.Name)
        and node.test.left.id == "__name__"
        and len(node.test.comparators) == 1
        and isinstance(node.test.comparators[0], ast.Constant)
        and node.test.comparators[0].value == "__main__"
    )


def _entry_exit_expr(tree: ast.Module) -> ast.expr | None:
    for guard in (n for n in tree.body if _is_main_guard(n)):
        for node in ast.walk(guard):
            if isinstance(node, ast.Call) and _call_name(node) in EXIT_CALL_NAMES:
                return node.args[0] if node.args else ast.Constant(value=None)
    return None


def _module_can_exit_nonzero_outside_the_entry(tree: ast.Module) -> bool:
    guarded = {id(n) for g in tree.body if _is_main_guard(g) for n in ast.walk(g)}
    return any(
        isinstance(node, ast.Call)
        and id(node) not in guarded
        and _call_name(node) in EXIT_CALL_NAMES
        and not _is_zero(node.args[0] if node.args else None)
        for node in ast.walk(tree)
    )


def _function_only_succeeds(tree: ast.Module, name: str) -> bool:
    func = next(
        (n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name), None
    )
    if func is None or _module_can_exit_nonzero_outside_the_entry(tree):
        return False
    own = list(_own_nodes(func))
    if any(isinstance(n, ast.Raise) for n in own):
        return False
    return all(_is_zero(n.value) for n in own if isinstance(n, ast.Return))


def _entry_only_exits_zero(tree: ast.Module) -> bool:
    expr = _entry_exit_expr(tree)
    if expr is None:
        return False
    if _is_zero(expr):
        return not _module_can_exit_nonzero_outside_the_entry(tree)
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
        return _function_only_succeeds(tree, expr.func.id)
    return False


def _help_texts(tree: ast.Module) -> list[str]:
    texts = [ast.get_docstring(tree) or ""]
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _call_name(node) == "ArgumentParser":
            texts.extend(
                kw.value.value
                for kw in node.keywords
                if kw.arg in {"description", "epilog"}
                and isinstance(kw.value, ast.Constant)
                and isinstance(kw.value.value, str)
            )
    return texts


def _unconditional_success_reasons(source: str) -> list[str]:
    tree = ast.parse(source)
    reasons = []
    if _entry_only_exits_zero(tree):
        reasons.append("its entry point can only exit 0")
    text = " ".join(_help_texts(tree)).lower()
    phrases = [p for p in WARN_ONLY_PHRASES if p in text]
    if phrases:
        reasons.append(f"its docstring or --help says {', '.join(repr(p) for p in phrases)}")
    return reasons


def _soft_ci_targets(workflow: dict) -> set[str]:
    hard: set[str] = set()
    soft: set[str] = set()
    for job in (workflow.get("jobs") or {}).values():
        for step in job.get("steps") or []:
            run = step.get("run")
            if not isinstance(run, str):
                continue
            step_soft = job.get("continue-on-error") is True or step.get("continue-on-error") is True
            for line in run.splitlines():
                for match in MAKE_INVOCATION.finditer(line):
                    targets = {w for w in match.group(1).split() if not w.startswith("-") and "=" not in w}
                    (soft if step_soft or "|| true" in line else hard).update(targets)
    return soft - hard


SOFT_CI_TARGETS = _soft_ci_targets(CI)


def _gate_violations(target: str, entry: dict, source: str, soft_ci_targets: set[str]) -> list[str]:
    warn_only = entry.get("warn_only", False)
    if not isinstance(warn_only, bool):
        return [f"{target}: warn_only must be true or false, got {warn_only!r}"]
    problems = []
    if warn_only and not entry["ci"]:
        problems.append(f"{target}: warn_only applies to gates CI runs; this entry has ci = false")
    if warn_only and not str(entry.get("reason", "")).strip():
        problems.append(f"{target}: warn_only = true needs a reason a reviewer can check")
    if entry["ci"] and not warn_only:
        reasons = _unconditional_success_reasons(source)
        if entry.get("via", target) in soft_ci_targets:
            reasons.append("its CI step runs with continue-on-error or || true")
        problems.extend(
            f"{target}: CI cannot fail on this gate ({why}); make it blocking or set warn_only = true with a reason"
            for why in reasons
        )
    return problems


@pytest.mark.parametrize("target", sorted(t for t, g in REGISTRY.items() if g["ci"]))
def test_ci_gate_that_cannot_fail_declares_warn_only_with_a_reason(target):
    entry = REGISTRY[target]
    source = (ROOT / entry["script"]).read_text()
    assert _gate_violations(target, entry, source, SOFT_CI_TARGETS) == []


@pytest.mark.parametrize("target", sorted(t for t, g in REGISTRY.items() if "warn_only" in g))
def test_warn_only_entry_is_a_ci_gate_with_a_reason(target):
    entry = REGISTRY[target]
    assert isinstance(entry["warn_only"], bool)
    assert entry["ci"] is True
    assert entry.get("reason", "").strip()


ALWAYS_ZERO_GATE = '''"""Pretend gate."""

import sys


def main() -> int:
    print("looked, found nothing to complain about")
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''

NORMAL_GATE = '''"""Pretend gate."""

import sys


def main() -> int:
    findings = ["x"]
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
'''

DOCSTRING_ONLY_GATE = '''"""Report mode by default (exit 0, findings listed)."""

import sys


def main() -> int:
    findings = ["x"]
    return 1 if "--strict" in sys.argv and findings else 0


if __name__ == "__main__":
    sys.exit(main())
'''

SOFT_WORKFLOW = """
jobs:
  lint:
    steps:
      - run: make format-check
      - name: advisory
        run: make soft-gate other-gate
        continue-on-error: true
      - run: make other-gate
      - run: make tail-gate || true
"""


def test_gate_script_that_always_exits_zero_is_rejected_without_warn_only():
    entry = {"script": "scripts/x.py", "ci": True}
    problems = _gate_violations("x", entry, ALWAYS_ZERO_GATE, set())
    assert len(problems) == 1
    assert "entry point can only exit 0" in problems[0]
    assert "warn_only = true" in problems[0]


def test_gate_script_that_always_exits_zero_is_accepted_with_warn_only_and_reason():
    entry = {"script": "scripts/x.py", "ci": True, "warn_only": True, "reason": "report-only inventory, 3 findings"}
    assert _gate_violations("x", entry, ALWAYS_ZERO_GATE, set()) == []


def test_warn_only_without_a_reason_is_rejected():
    entry = {"script": "scripts/x.py", "ci": True, "warn_only": True}
    assert any("needs a reason" in p for p in _gate_violations("x", entry, ALWAYS_ZERO_GATE, set()))
    blank = {**entry, "reason": "   "}
    assert any("needs a reason" in p for p in _gate_violations("x", blank, ALWAYS_ZERO_GATE, set()))


def test_warn_only_on_a_gate_ci_does_not_run_is_rejected():
    entry = {"script": "scripts/x.py", "ci": False, "warn_only": True, "reason": "local only"}
    assert any("ci = false" in p for p in _gate_violations("x", entry, NORMAL_GATE, set()))


def test_warn_only_must_be_a_boolean():
    entry = {"script": "scripts/x.py", "ci": True, "warn_only": "yes", "reason": "r"}
    assert any("true or false" in p for p in _gate_violations("x", entry, NORMAL_GATE, set()))


def test_normal_blocking_gate_is_accepted():
    entry = {"script": "scripts/x.py", "ci": True}
    assert _gate_violations("x", entry, NORMAL_GATE, set()) == []


def test_gate_that_only_says_report_mode_in_its_docstring_is_rejected_without_warn_only():
    entry = {"script": "scripts/x.py", "ci": True}
    problems = _gate_violations("x", entry, DOCSTRING_ONLY_GATE, set())
    assert len(problems) == 1
    assert "'report mode'" in problems[0]


def test_gate_whose_help_says_non_blocking_is_rejected_without_warn_only():
    source = NORMAL_GATE.replace(
        "sys.exit(main())",
        'import argparse\n    argparse.ArgumentParser(description="Reports findings (non-blocking).").parse_args()\n    sys.exit(main())',
    )
    problems = _gate_violations("x", {"script": "scripts/x.py", "ci": True}, source, set())
    assert len(problems) == 1
    assert "'non-blocking'" in problems[0]


def test_helper_that_exits_nonzero_keeps_an_all_zero_main_from_being_flagged():
    source = ALWAYS_ZERO_GATE.replace("import sys\n", "import sys\n\n\ndef _fail():\n    sys.exit(1)\n", 1)
    assert _gate_violations("x", {"script": "scripts/x.py", "ci": True}, source, set()) == []


def test_main_that_raises_keeps_an_all_zero_main_from_being_flagged():
    source = ALWAYS_ZERO_GATE.replace("    return 0", '    raise RuntimeError("boom")')
    assert _gate_violations("x", {"script": "scripts/x.py", "ci": True}, source, set()) == []


def test_ci_step_with_continue_on_error_is_found_and_a_hard_step_clears_it():
    soft = _soft_ci_targets(yaml.safe_load(SOFT_WORKFLOW))
    assert soft == {"soft-gate", "tail-gate"}


def test_gate_whose_only_ci_step_continues_on_error_is_rejected_without_warn_only():
    entry = {"script": "scripts/x.py", "ci": True, "via": "soft-gate"}
    problems = _gate_violations("x", entry, NORMAL_GATE, {"soft-gate"})
    assert len(problems) == 1
    assert "continue-on-error" in problems[0]
    declared = {**entry, "warn_only": True, "reason": "CI step is advisory"}
    assert _gate_violations("x", declared, NORMAL_GATE, {"soft-gate"}) == []
