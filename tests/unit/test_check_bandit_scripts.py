"""New bandit findings under scripts/ and tests/ fail; the counted old ones do not."""

from __future__ import annotations

import json

from scripts import check_bandit_scripts as check


def test_a_new_finding_fails_until_it_is_counted_and_one_more_fails_again(tmp_path, capsys) -> None:
    source = tmp_path / "probe.py"
    source.write_text('A = "/tmp/a"\n')
    arguments = ["--root", str(tmp_path), "--baseline", str(tmp_path / "baseline.json")]
    assert check.main(arguments) == 1
    assert "probe.py:1: B108" in capsys.readouterr().out
    assert check.main([*arguments, "--update-baseline"]) == 0
    assert list(json.loads((tmp_path / "baseline.json").read_text()).values()) == [1]
    assert check.main(arguments) == 0
    source.write_text('A = "/tmp/a"\nB = "/tmp/b"\n')
    assert check.main(arguments) == 1


def test_no_report_from_bandit_is_not_a_pass(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(check.subprocess, "run", lambda *_a, **_k: check.argparse.Namespace(stdout=""))
    assert check.main(["--root", str(tmp_path)]) == 2


def test_a_file_or_directory_bandit_cannot_read_is_not_a_pass(tmp_path) -> None:
    (tmp_path / "broken.py").write_text("def (:\n")
    assert check.main(["--root", str(tmp_path)]) == 2
    assert check.main(["--root", str(tmp_path / "gone")]) == 2
