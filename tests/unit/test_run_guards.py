"""The checks on a whole pytest run: leaked state files and shuffled order."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests import run_guards


def _session() -> SimpleNamespace:
    return SimpleNamespace(config=SimpleNamespace(), exitstatus=pytest.ExitCode.OK)


@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    directory = tmp_path / ".state"
    monkeypatch.setattr(run_guards, "STATE_DIR", directory)
    monkeypatch.setattr(run_guards, "_before", {})
    return directory


def test_a_run_that_leaves_a_state_file_fails_and_names_it(state_dir, capsys) -> None:
    session = _session()
    run_guards.remember_state_files(session)
    (state_dir / "halt_causes").mkdir(parents=True)
    (state_dir / "halt_causes/fills_lost.json").write_text("{}")
    run_guards.report_leaked_state_files(session, pytest.ExitCode.OK)
    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
    assert "halt_causes/fills_lost.json" in capsys.readouterr().out


def test_a_state_file_that_was_there_before_is_no_leak_until_it_changes(state_dir) -> None:
    state_dir.mkdir()
    (state_dir / "old.json").write_text("1")
    session = _session()
    run_guards.remember_state_files(session)
    run_guards.report_leaked_state_files(session, pytest.ExitCode.OK)
    assert session.exitstatus == pytest.ExitCode.OK
    (state_dir / "old.json").write_text("changed")
    run_guards.report_leaked_state_files(session, pytest.ExitCode.OK)
    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED


def test_a_state_file_that_a_run_removed_fails_it(state_dir) -> None:
    state_dir.mkdir()
    (state_dir / "kill_switch.json").write_text("1")
    session = _session()
    run_guards.remember_state_files(session)
    (state_dir / "kill_switch.json").unlink()
    run_guards.report_leaked_state_files(session, pytest.ExitCode.OK)
    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED


def test_an_xdist_worker_leaves_the_check_to_the_controller(state_dir) -> None:
    session = _session()
    session.config.workerinput = {}
    state_dir.mkdir()
    (state_dir / "new.json").write_text("1")
    run_guards.report_leaked_state_files(session, pytest.ExitCode.OK)
    assert session.exitstatus == pytest.ExitCode.OK


def test_shuffling_keeps_files_together_and_is_the_same_for_every_worker(monkeypatch) -> None:
    items = [SimpleNamespace(nodeid=f"tests/{name}.py::test_{n}") for name in ("a", "b") for n in range(20)]
    original = list(items)
    monkeypatch.delenv(run_guards.SEED_ENV, raising=False)
    run_guards.shuffle_items(items)
    assert items == original
    monkeypatch.setenv(run_guards.SEED_ENV, "1")
    again = list(items)
    run_guards.shuffle_items(items)
    run_guards.shuffle_items(again)
    assert items == again != original
    assert [item.nodeid[6] for item in items] == ["a"] * 20 + ["b"] * 20
    assert sorted(item.nodeid for item in items) == sorted(item.nodeid for item in original)
