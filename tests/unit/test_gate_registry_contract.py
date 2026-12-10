"""Gate registry contract: every gate script is registered, reachable, and wired.

The agent docs used to carry this as prose ("run make check", "CI runs X"), and
it drifted: agent-docs-check sat in `make check` but never in CI. The registry
in scripts/gates.toml is now the single statement, and this test holds it true.
"""

import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = tomllib.loads((ROOT / "scripts/gates.toml").read_text())["gate"]
MAKEFILE = (ROOT / "Makefile").read_text()
CI = (ROOT / ".github/workflows/ci.yml").read_text()
GATE_GLOBS = ("check_*.py", "*_guard.py", "*_gate.py", "*_scan.py")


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
    prereqs = recipe.split("\n", 1)[0].split(":", 1)[1].split("##", 1)[0].split()
    reached = script in recipe or any(script in (_make_recipe(p) or "") for p in prereqs)
    assert reached, f"make {target} never runs {script}"


@pytest.mark.parametrize("target", sorted(t for t, g in REGISTRY.items() if g["ci"]))
def test_ci_gate_runs_in_the_ci_workflow(target):
    via = REGISTRY[target].get("via", target)
    if via != target:
        prereqs = (_make_recipe(via) or "").split("\n", 1)[0]
        assert re.search(rf"\b{re.escape(target)}\b", prereqs), f"make {via} does not depend on {target}"
    assert re.search(rf"make[^\n]*\b{re.escape(via)}\b", CI), f"ci.yml never runs make {via}"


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
