"""Every promtool unit-test file under config/monitoring/alerts must run in `make alert-rules-test`.

On 2026-12-14 a new alert_delivery_health_test.yaml was added while the target ran only
rules_test.yaml, so CI stayed green no matter what the new rules did.
"""

import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ALERTS = REPO / "config" / "monitoring" / "alerts"


def _dry_run_commands() -> str:
    out = subprocess.run(
        ["make", "-n", "alert-rules-test"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout


def test_alert_rules_test_runs_every_promtool_test_file() -> None:
    test_files = sorted(ALERTS.glob("*_test.yaml"))
    commands = _dry_run_commands()
    test_lines = [line for line in commands.splitlines() if " test rules " in line]
    missing = [f.name for f in test_files if not any(f.relative_to(REPO).as_posix() in line for line in test_lines)]
    assert test_files, "expected at least one promtool test file"
    assert not missing, f"promtool test files never run by make alert-rules-test: {missing}"
