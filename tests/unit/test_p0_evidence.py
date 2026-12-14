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


@pytest.mark.parametrize(
    "command",
    [
        "echo tests/unit/test_shared_admission.py",
        "taskset -c 0 echo scripts/roadmap/unit_07_kernel_check.py",
        "taskset -c 0 python scripts/roadmap/unit_07_kernel_check.py --help",
        "taskset -p 0 python scripts/roadmap/unit_07_kernel_check.py",
        "taskset -c invalid python scripts/roadmap/unit_07_kernel_check.py",
        "pytest --collect-only tests/unit/test_shared_admission.py",
        "pytest --help tests/unit/test_shared_admission.py",
        "pytest -q # tests/unit/test_shared_admission.py",
        "pytest tests/unit/test_shared_admission.py ; true",
        "python -c 'pass' scripts/roadmap/unit08_signal_bench.py",
        "python scripts/roadmap/unit08_signal_bench.py --help",
        "pytest tests/unit/test_shared_admission.py.bak",
    ],
)
def test_met_rejects_reference_without_a_measurement_command(command):
    with pytest.raises(ValueError):
        gate.check_unit(TABLE.replace("pytest tests/unit/test_shared_admission.py", command), TARGETS)


@pytest.mark.parametrize(
    "command",
    [
        "UV_OFFLINE=1 uv run --no-sync python -u scripts/roadmap/unit08_signal_bench.py --samples 1000000",
        ".venv/bin/python -m pytest -q tests/unit/test_shared_admission.py",
        "taskset -c 0 python -u scripts/roadmap/unit_07_kernel_check.py --samples 1000000 --cases 1000000000",
        "uv run pytest -n 2 --no-cov tests/unit/test_shared_admission.py",
    ],
)
def test_met_accepts_measurement_commands_without_running_them(command):
    assert gate.check_unit(TABLE.replace("pytest tests/unit/test_shared_admission.py", command), TARGETS)[0][0] == "MET"


def test_evidence_rejects_a_link_to_inputs_outside_the_checkout(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    inputs = root / "tests" / "unit"
    inputs.mkdir(parents=True)
    external = tmp_path / "external.py"
    external.write_text("pass")
    (inputs / "test_shared_admission.py").symlink_to(external)
    monkeypatch.setattr(gate, "ROOT", root)
    with pytest.raises(ValueError):
        gate.check_unit(TABLE, TARGETS)


@pytest.mark.parametrize(
    "local,production,expected",
    [
        ("MET", "MET", 0),
        ("NOT_MET", "MET", 1),
        ("MET", "NEEDS_PROD", 1),
        ("NEEDS_BROKER", "MET", 1),
        ("MET", "NEEDS_GITHUB", 1),
    ],
)
def test_completion_requires_both_scopes_for_every_metric(tmp_path, monkeypatch, capsys, local, production, expected):
    (tmp_path / "metrics-spec-t3.md").write_text("synthetic")
    unit = tmp_path / "p0"
    unit.mkdir()
    row = TABLE.splitlines()[2].replace("NEEDS_PROD", production).replace("| MET |", f"| {local} |", 1)
    (unit / "unit-01.md").write_text("\n".join([*TABLE.splitlines()[:2], row]))
    monkeypatch.setattr(gate, "ROADMAP", tmp_path)
    monkeypatch.setattr(gate, "targets", lambda _: {"01": TARGETS[:1]})
    monkeypatch.setattr("sys.argv", ["check_p0_evidence", "--require-complete"])
    assert gate.main() == expected
    assert ("Count" in capsys.readouterr().err) is bool(expected)
