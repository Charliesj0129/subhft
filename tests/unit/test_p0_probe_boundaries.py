"""Negative controls for local P0 measurements."""

import sys

import pytest


def test_process_crash_probe_rejects_disabled_fsync(tmp_path, monkeypatch):
    from scripts.roadmap import unit09_crash_probe as probe

    monkeypatch.setenv("HFT_WAL_FILE_FSYNC", "0")
    monkeypatch.setattr(sys, "argv", ["probe", "--cases", "3", "--directory", str(tmp_path)])
    with pytest.raises(SystemExit) as failure:
        probe.main()
    assert failure.value.code == 2


def test_risk_thresholds_include_instrumented_throughput():
    from scripts.roadmap import unit_07_kernel_check as probe

    assert probe.thresholds_met(100, 1000, 5000, 10_000_000)
    assert not probe.thresholds_met(100, 1000, 5000, 9_999_999)
    assert not probe.thresholds_met(100, 1000, 5001, 10_000_000)


@pytest.mark.parametrize(
    ("kernel", "control", "host"), [(950, 1000, True), (1500, 1000, True), (1501, 1000, False), (0, 1000, False)]
)
def test_a_missed_tail_is_the_hosts_only_when_other_code_is_interrupted_as_often(kernel, control, host):
    from scripts.roadmap import unit_07_kernel_check as probe

    assert probe.host_sets_the_tail(kernel, control) is host


@pytest.mark.parametrize("invalid", ["missing", "duplicate", "totals", "partial", "complete"])
def test_branch_evidence_includes_all_domains(tmp_path, invalid, monkeypatch, capsys):
    from scripts.roadmap import unit10_branch_check as check

    modules = []
    for domain in check.DOMAINS:
        path = tmp_path / domain / "logic.py"
        path.parent.mkdir()
        path.touch()
        covered = 1 if domain == "risk" and invalid == "partial" else 2
        modules.append(
            f'<class filename="{domain}/logic.py"><lines><line number="1" branch="true" condition-coverage="{covered * 50}% ({covered}/2)"/></lines></class>'
        )
    if invalid == "missing":
        modules.pop()
    if invalid == "duplicate":
        modules.append(modules[0])
    report = tmp_path / "coverage.xml"
    hits = 7 if invalid in ("partial", "totals") else 8
    report.write_text(f'<coverage branches-covered="{hits}" branches-valid="8">{"".join(modules)}</coverage>')
    monkeypatch.setattr(check, "SOURCE", tmp_path)
    monkeypatch.setattr(sys, "argv", ["probe", str(report)])
    assert check.main() == {"complete": 0, "partial": 1}.get(invalid, 2)
    if invalid == "partial":
        assert "risk/logic.py:1" in capsys.readouterr().err


def test_branch_evidence_rejects_xml_entities(tmp_path, monkeypatch):
    from scripts.roadmap import unit10_branch_check as check

    report = tmp_path / "coverage.xml"
    report.write_text('<!DOCTYPE coverage [<!ENTITY n "1">]><coverage branches-valid="&n;"/>')
    monkeypatch.setattr(sys, "argv", ["probe", str(report)])
    assert check.main() == 2
