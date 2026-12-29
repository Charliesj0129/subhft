"""scripts/smart_check.sh: a SMART value that cannot be read is not a zero."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "smart_check.sh"
SECTORS = "  5 Reallocated_Sector_Ct   0x0033   100   100   010    Pre-fail  Always       -       {}"
HOURS = "  9 Power_On_Hours          0x0032   099   099   000    Old_age   Always       -       4321"


def _run(tmp_path: Path, lines: list[str]) -> tuple[int, str]:
    """The exit code and the metrics written, with a stand-in smartctl that prints the lines."""
    for name, text in (
        ("sudo", '#!/bin/sh\nexec "$@"\n'),
        ("smartctl", "#!/bin/sh\ncat <<'E'\n" + "\n".join(lines) + "\nE\n"),
    ):
        (tmp_path / name).write_text(text)
        (tmp_path / name).chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "TEXTFILE_DIR": str(tmp_path)}
    done = subprocess.run(["bash", str(SCRIPT), "/dev/sdz"], env=env, capture_output=True, text=True, timeout=30)
    written = (tmp_path / "smartmon.prom").read_text()
    return done.returncode, "\n".join(line for line in written.splitlines() if not line.startswith("#"))


def test_an_unreadable_value_is_not_written_as_zero(tmp_path: Path) -> None:
    code, metrics = _run(tmp_path, [SECTORS.format(7), HOURS])
    assert code == 0
    assert 'smartmon_reallocated_sectors{device="/dev/sdz"} 7' in metrics
    assert 'smartmon_power_on_hours{device="/dev/sdz"} 4321' in metrics
    assert "smartmon_temperature_celsius" not in metrics

    code, metrics = _run(tmp_path, [HOURS])
    assert code != 0
    assert "smartmon_reallocated_sectors" not in metrics
    assert "smartmon_power_on_hours" in metrics
