"""scripts/harness_check.py puts each red in a class only when the output shows it, and is never green by default."""

from __future__ import annotations

import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

from scripts import base_failures, harness_check
from scripts.harness_check import ENVIRONMENT, MAIN_RED, PRODUCT, TEST, UNSORTED, Base, Change

SOURCE = "src/hft_platform/core/pricing.py"
UNIT = "tests/unit/test_pricing.py"
TEST_ID = f"{UNIT}::test_round"
CLEAN_BASE = Base(compared=True)


def change(*files: str, imports: bool = True) -> Change:
    return Change(files or [SOURCE], lambda test: imports)


@pytest.mark.parametrize(
    "reason",
    [
        "Failed: Timeout (>10.0s) from pytest-timeout.",
        "ConnectionRefusedError: [Errno 111] Connection refused",
        "clickhouse_connect.driver.exceptions.ConnectionError: unreachable",
        "OSError: [Errno 28] No space left on device",
        "ModuleNotFoundError: No module named 'docker'",
    ],
)
def test_a_test_that_cannot_reach_what_it_needs_is_environment(reason):
    assert harness_check.sort_test(TEST_ID, reason, change(), CLEAN_BASE).cls == ENVIRONMENT


@pytest.mark.parametrize(
    "reason",
    [
        "AssertionError: assert 'Connection refused' == 'ok'",
        "AssertionError: Timeout (>10.0s) was not logged",
        "ModuleNotFoundError: No module named 'hft_platform.gone'",
    ],
)
def test_words_of_an_outage_inside_an_assertion_are_not_environment(reason):
    assert harness_check.sort_test(TEST_ID, reason, change(), CLEAN_BASE).cls == PRODUCT


@pytest.mark.parametrize(
    "line",
    [
        "pytest timed out after 30s",
        "Killed by signal 9",
        "make: *** [Makefile:93: test-changed] Error 137",
        "uv: command not found",
        "curl: (6) Could not resolve host: pypi.org",
        "[gw0] node down: Not properly terminated",
    ],
)
def test_a_step_that_did_not_finish_is_environment(line):
    [red] = harness_check.sort_output("tests", f"collecting\n{line}\n", 2, change(), CLEAN_BASE)
    assert red.cls == ENVIRONMENT and red.evidence == line


def test_output_no_rule_reads_is_unsorted_and_keeps_its_last_error():
    [red] = harness_check.sort_output("gate", "start\nerror: something new\ndone\n", 1, change(), CLEAN_BASE)
    assert (red.cls, red.evidence) == (UNSORTED, "error: something new")


def test_a_linked_failure_that_passes_at_the_base_is_product_and_the_same_one_at_the_base_is_not():
    assert harness_check.sort_test(TEST_ID, "assert 1 == 2", change(), CLEAN_BASE).cls == PRODUCT
    old = Base(compared=True, tests={TEST_ID})
    assert harness_check.sort_test(TEST_ID, "assert 1 == 2", change(), old).cls == MAIN_RED


def test_without_a_comparison_nothing_is_called_product_or_old():
    red = harness_check.sort_test(TEST_ID, "assert 1 == 2", change(), Base())
    assert red.cls == UNSORTED and "not compared" in red.note


def test_a_failure_nothing_links_to_the_change_is_unsorted():
    assert harness_check.sort_test(TEST_ID, "assert 1 == 2", change(imports=False), CLEAN_BASE).cls == UNSORTED


def test_only_tests_changed_is_test_and_a_changed_test_beside_changed_code_is_unsorted():
    assert harness_check.sort_test(TEST_ID, "assert 1 == 2", change(UNIT, imports=False), CLEAN_BASE).cls == TEST
    both = harness_check.sort_test(TEST_ID, "assert 1 == 2", change(SOURCE, UNIT), CLEAN_BASE)
    assert both.cls == UNSORTED


@pytest.mark.parametrize(("changed", "expected"), [(SOURCE, PRODUCT), (UNIT, TEST), ("README.md", UNSORTED)])
def test_a_finding_takes_the_class_of_the_changed_file_it_names(changed, expected):
    named = UNIT if changed == UNIT else SOURCE
    [red] = harness_check.sort_output("ruff check", f"{named}:3:1: F401 unused\n", 1, change(changed), CLEAN_BASE)
    assert red.cls == expected


def test_a_finding_already_at_the_base_is_old_even_after_its_line_moved_and_a_second_one_is_not():
    old = Base(compared=True, findings=Counter([harness_check.finding_key(f"{SOURCE}:3:1: F401 unused")]))
    output = f"{SOURCE}:9:1: F401 unused\n{SOURCE}:12:1: F401 unused\n"
    reds = harness_check.sort_output("ruff check", output, 1, change(), old)
    assert [red.cls for red in reds] == [MAIN_RED, PRODUCT]


def test_only_blocking_discipline_findings_are_reds():
    output = (
        f"CRITICAL: [HFT-D001] {SOURCE}:1 — old debt\n"
        f"HIGH: [HFT-T001] {SOURCE}:2 — unguarded loop\n"
        "FAILED: blocking violations found.\n"
    )
    [red] = harness_check.sort_output("discipline", output, 1, change(), CLEAN_BASE)
    assert "HFT-T001" in red.evidence


@pytest.mark.parametrize(("changed", "expected"), [(SOURCE, ENVIRONMENT), ("pyproject.toml", UNSORTED)])
def test_a_resolution_failure_is_unsorted_only_when_the_change_edits_dependencies(changed, expected):
    output = "error: No solution found when resolving dependencies:\n"
    [red] = harness_check.sort_output("setup", output, 1, change(changed), CLEAN_BASE)
    assert red.cls == expected


def test_a_saved_log_reports_each_red_once_and_skips_the_job_that_only_sums_up():
    def line(job: str, text: str) -> str:
        return f"{job}\tstep\t2026-01-01T00:00:00Z {text}\n"

    log = "".join(line(f"shard {n}", f"FAILED {TEST_ID} - assert 1 == 2") for n in (1, 2))
    log += line("all shards", "  SHARDS_RESULT: failure")
    [red] = harness_check.sort_log(log, change(), CLEAN_BASE)
    assert red.cls == PRODUCT
    at_base = harness_check.base_from_log(line("tests", f"FAILED {TEST_ID} - assert 1 == 2"))
    assert harness_check.sort_log(log, change(), at_base)[0].cls == MAIN_RED


def test_memory_addresses_do_not_make_an_old_failure_new():
    at_base = harness_check.base_from_log(f"FAILED {TEST_ID} - assert <A at 0x1a> is None\n")
    assert harness_check.sort_test(TEST_ID, "assert <A at 0x2b> is None", change(), at_base).cls == MAIN_RED


def test_the_comparison_is_read_back_from_what_base_failures_prints():
    here = {TEST_ID: "boom", f"{UNIT}::test_new": "boom"}
    said = "\n".join(base_failures.verdicts(here, {TEST_ID: "boom"}))
    assert base_failures.comparison(said) == {TEST_ID}
    assert base_failures.comparison("FAIL not compared with origin/main: timed out") is None


def test_a_timeout_a_kill_and_a_missing_program_become_evidence(tmp_path):
    sleeper = [sys.executable, "-c", "import time; time.sleep(30)"]
    output, code = harness_check.run(sleeper, tmp_path, timeout=0.2)
    assert code == 124 and "timed out after" in output
    output, code = harness_check.run(["no-such-program-here"], tmp_path)
    assert code == 127 and "command not found" in output
    output, code = harness_check.run([sys.executable, "-c", "import os; os.kill(os.getpid(), 9)"], tmp_path)
    assert code < 0 and "Killed by signal 9" in output


@pytest.mark.parametrize(
    ("output", "gap"),
    [
        (harness_check.NO_SELECTION, "empty selection"),
        ("3 skipped in 0.1s", "no test ran"),
        ("no tests ran in 0.1s", "no test ran"),
    ],
)
def test_a_test_step_that_compared_nothing_is_unverified(monkeypatch, tmp_path, output, gap):
    monkeypatch.setattr(harness_check, "run", lambda *args, **kwargs: (output, 0))
    reds, gaps = harness_check.test_step(tmp_path, change())
    assert not reds and gap in gaps[0]
    assert harness_check.report("money", False, [SOURCE], reds, gaps)["status"] == "unverified"


def test_passing_tests_are_green(monkeypatch, tmp_path):
    monkeypatch.setattr(harness_check, "run", lambda *args, **kwargs: ("===== 3 passed in 1.0s =====", 0))
    reds, gaps = harness_check.test_step(tmp_path, change())
    result = harness_check.report("other", False, [SOURCE], reds, gaps)
    assert result["status"] == "green" and result["sibling_places"] == []


def test_a_red_static_check_is_run_again_at_the_branch_point(tmp_path, monkeypatch):
    def git(*args: str) -> None:
        identity = ["-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", *identity, *args], cwd=tmp_path, check=True, capture_output=True)

    (tmp_path / "old.txt").write_text("src/a.py:3:1: F401 unused\n")
    git("init", "-q")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    (tmp_path / "old.txt").write_text("changed after the commit\n")
    show = [sys.executable, "-c", "print(open('old.txt').read(), end=''); raise SystemExit(1)"]
    monkeypatch.setattr(harness_check, "static_checks", lambda root, files: [("lint", show)])
    base = harness_check.base_findings(tmp_path, "lint", ["old.txt"])
    assert base.compared and list(base.findings) == ["src/a.py: F401 unused"]
    monkeypatch.setattr(harness_check.select_tests, "DEFAULT_BASE", "no-such-ref")
    assert not harness_check.base_findings(tmp_path, "lint", ["old.txt"]).compared


def test_no_changed_file_is_unverified(monkeypatch, tmp_path):
    monkeypatch.setattr(harness_check.select_tests, "changed_files", lambda base: [])
    monkeypatch.setattr(harness_check, "level_of", lambda root: ("other", False, ""))
    result, _ = harness_check.check(tmp_path)
    assert result["status"] == "unverified" and harness_check.EXIT["unverified"] != 0


def test_the_command_sorts_a_saved_log_and_prints_json(tmp_path):
    (tmp_path / "tests/unit").mkdir(parents=True)
    (tmp_path / UNIT).write_text("import hft_platform.core.pricing\n")
    (tmp_path / "changed").write_text(f"{SOURCE}\n")
    (tmp_path / "log").write_text(f"FAILED {TEST_ID} - assert 1 == 2\n")
    script = str(harness_check.ROOT / "scripts/harness_check.py")
    command = [sys.executable, script, "--log", str(tmp_path / "log"), "--changed", str(tmp_path / "changed")]
    done = subprocess.run(
        [*command, "--tree", str(tmp_path), "--base-green"], capture_output=True, text=True, cwd=Path(tmp_path)
    )
    result = json.loads(done.stdout[done.stdout.index("\n{\n") :])
    assert done.returncode == 1
    assert result["reds"][0]["class"] == PRODUCT and result["reds"][0]["evidence"].startswith("FAILED")


def test_a_deleted_product_file_still_calls_for_the_whole_tree_checks(tmp_path):
    names = [name for name, _ in harness_check.static_checks(tmp_path, ["src/hft_platform/gone.py"])]
    assert names == ["comment ratchet", "discipline", "mypy"]


def test_a_new_failure_beside_an_old_teardown_error_is_not_old():
    old = f"ERROR {TEST_ID} - AssertionError: old leak\n"
    at_base = harness_check.base_from_log(old)
    [red] = harness_check.sort_output("tests", f"FAILED {TEST_ID} - value broke\n{old}", 1, change(), at_base)
    assert red.cls == PRODUCT and "value broke" in red.evidence


def test_a_syntax_error_and_a_lint_finding_are_not_hidden_by_other_reds():
    known = f"{SOURCE}:3:1: F401 unused\n"
    broken = f"{UNIT}:1:7: invalid-syntax: Expected ')'\nerror: Failed to parse {UNIT}:1:7: Expected ')'\n"
    at_base = harness_check.base_from_log(known + f"FAILED {TEST_ID} - boom\n")
    reds = harness_check.sort_output("ruff", known + broken, 1, change(SOURCE, UNIT), at_base)
    assert [red.cls for red in reds] == [MAIN_RED, TEST, TEST]
    mixed = f"FAILED {TEST_ID} - boom\n{SOURCE}:9:1: F841 unused\n"
    assert [red.cls for red in harness_check.sort_log(mixed, change(), at_base)] == [MAIN_RED, PRODUCT]


def test_a_job_that_sums_up_keeps_a_failure_of_its_own():
    log = f"shard 1\tstep\t2026-01-01T00:00:00Z FAILED {TEST_ID} - boom\n"
    log += f"all shards\tstep\t2026-01-01T00:00:00Z FAILED {UNIT}::test_only_here - boom\n"
    log += "all shards\tstep\t2026-01-01T00:00:00Z SHARDS_RESULT: failure\n"
    assert {red.id for red in harness_check.sort_log(log, change(), CLEAN_BASE)} == {
        TEST_ID,
        f"{UNIT}::test_only_here",
    }


def test_a_named_failure_is_red_whatever_the_exit_code(tmp_path, monkeypatch):
    assert harness_check.sort_output("tests", f"FAILED {TEST_ID} - boom\n", 0, change(), CLEAN_BASE)
    (tmp_path / "Makefile").write_text("all:\n\tfalse\n")
    monkeypatch.setenv("MAKEFLAGS", "-i")
    assert harness_check.run(["make"], tmp_path)[1] != 0
