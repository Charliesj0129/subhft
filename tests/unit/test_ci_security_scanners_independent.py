"""Each security scanner in CI runs even when an earlier scanner failed.

Regression: the Security Scan job ran pip-audit, bandit, gitleaks and the license
check as sequential steps with the default `if: success()`. While pip-audit was red
(unfixed orjson advisories) bandit never ran, and two B608 findings in
ops/backup.py reached main unseen. A scanner that is skipped reports nothing, so a
skip must never depend on another scanner's verdict.
"""

from __future__ import annotations

from pathlib import Path

import yaml

CI = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"
ALWAYS = ("!cancelled()", "always()")


def _security_steps() -> list[dict]:
    jobs = yaml.safe_load(CI.read_text())["jobs"]
    return jobs["security"]["steps"]


def _scanner_steps(steps: list[dict]) -> list[dict]:
    """Steps after the first scanner, excluding the setup steps before it."""
    first = next(i for i, s in enumerate(steps) if s.get("name") == "Run pip-audit")
    return [s for s in steps[first + 1 :] if s.get("name")]


def test_every_scanner_after_the_first_runs_regardless_of_earlier_failures():
    later = _scanner_steps(_security_steps())

    assert later, "security job has no scanners after pip-audit"
    for step in later:
        condition = str(step.get("if", ""))
        assert any(c in condition for c in ALWAYS), f"{step['name']!r} is skipped when an earlier scanner fails"


def test_check_rejects_a_scanner_with_the_default_condition():
    steps = [
        {"uses": "actions/checkout"},
        {"name": "Run pip-audit", "run": "make security-audit"},
        {"name": "bandit", "run": "bandit"},
    ]

    offenders = [s for s in _scanner_steps(steps) if not any(c in str(s.get("if", "")) for c in ALWAYS)]

    assert [s["name"] for s in offenders] == ["bandit"]
