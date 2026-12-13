"""The strict performance gate rejects regressions and incomplete evidence."""

import json
from pathlib import Path

import pytest

from scripts.roadmap.unit10_performance_gate import main


@pytest.mark.parametrize(
    ("current", "expected"),
    [
        ([{"fullname": "a", "stats": {"median": 1.01}}], 0),
        ([{"fullname": "a", "stats": {"median": 1.0101}}], 1),
        ([{"fullname": "b", "stats": {"median": 1.0}}], 1),
        ([], 1),
        ([{"fullname": "a", "stats": {"median": 0}}], 1),
        ([{"fullname": "a", "stats": {"median": 1.0}}] * 2, 1),
    ],
)
def test_performance_gate_enforces_limit_and_complete_evidence(
    tmp_path: Path, current: list[dict], expected: int
) -> None:
    baseline_path = tmp_path / "baseline.json"
    current_path = tmp_path / "current.json"
    baseline_path.write_text(json.dumps({"benchmarks": [{"fullname": "a", "stats": {"median": 1.0}}]}))
    current_path.write_text(json.dumps({"benchmarks": current}))
    assert main(["--baseline", str(baseline_path), "--current", str(current_path)]) == expected
