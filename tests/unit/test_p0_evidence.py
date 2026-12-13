"""The roadmap inventory is a contract. Examples are inert document text."""

import pytest

from scripts import check_p0_evidence as gate

TABLE = f"""{gate.HEADER}
| --- | --- | --- | --- | --- | --- | --- |
| Count | 0 | `pytest tests/unit/test_shared_admission.py` | 0 of 50 | MET | NEEDS_PROD | synthetic |
| Time | ≤1 μs | — | unmeasured | NOT_MET | NEEDS_BROKER | requires integration |
"""
TARGETS = [("Count", "0"), ("Time", "≤1 μs")]


def test_p0_evidence_accepts_distinct_local_and_production_scopes():
    assert gate.check_unit(TABLE, TARGETS) == [("MET", "NEEDS_PROD"), ("NOT_MET", "NEEDS_BROKER")]


@pytest.mark.parametrize(
    ("source", "change"),
    [
        ("≤1 μs", "≤2 μs"),
        ("Time", "Count"),
        ("NEEDS_PROD", "OK"),
        ("NEEDS_BROKER", "MET"),
        ("0 of 50", "—"),
        ("0 of 50", "unmeasured"),
        ("pytest tests/unit/test_shared_admission.py", "true"),
        ("pytest tests/unit/test_shared_admission.py", "pytest /unverified/tests/unit/test_shared_admission.py"),
        ("synthetic", ""),
        ("tests/unit/test_shared_admission.py", "tests/unit/missing_evidence_case.py"),
        ("tests/unit/test_shared_admission.py", "tests/../tests/unit/test_shared_admission.py"),
        ("| Time", "Time"),
        ("| Time", "| extra | row |\n| Time"),
    ],
)
def test_p0_evidence_rejects_incomplete_or_weakened_rows(source, change):
    with pytest.raises(ValueError):
        gate.check_unit(TABLE.replace(source, change), TARGETS)


def test_p0_source_cannot_be_relaxed_in_step_with_the_evidence_table():
    spec = (gate.ROADMAP / "metrics-spec-t3.md").read_text()
    expected = gate.targets(spec)
    assert list(expected) == [f"{i:02d}" for i in range(1, 11)]
    assert sum(map(len, expected.values())) == 118
    with pytest.raises(ValueError, match="specification changed"):
        gate.targets(spec.replace("≤100 ns", "≤200 ns", 1))


def test_p0_inventory_fails_when_a_unit_is_unavailable(tmp_path, monkeypatch, capsys):
    spec = (gate.ROADMAP / "metrics-spec-t3.md").read_text()
    (tmp_path / "metrics-spec-t3.md").write_text(spec)
    monkeypatch.setattr(gate, "ROADMAP", tmp_path)
    monkeypatch.setattr("sys.argv", ["check_p0_evidence"])
    assert gate.main() == 1
    assert "unit-01.md" in capsys.readouterr().err
