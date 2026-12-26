"""The critical-test selection: domain classification, sharding and the fail-closed run (scripts/critical_tests.py)."""

import argparse
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts import critical_tests as ct

ROOT = Path(__file__).resolve().parents[2]


def pkg(*parts):
    return ".".join(["hft_platform", *parts])


MANIFEST_TEXT = """
[domains.risk]
sources = ["hft_platform.risk"]
names = ["*risk*"]

[domains.order]
dirs = ["tests/unit/order"]

[critical]
files = ["tests/unit/test_risk_a.py"]
"""

RISK_IMPORT = "from hft_platform.risk import engine\n\n\ndef test_x():\n    assert engine\n"
PLAIN = "def test_x():\n    assert True\n"


def make_repo(tmp_path, manifest=MANIFEST_TEXT, files=None, pyproject=""):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "critical_tests.toml").write_text(manifest)
    (tmp_path / "pyproject.toml").write_text(pyproject)
    for name, body in (files or {}).items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    return tmp_path


def findings(root):
    return ct.problems(root, ct.load_manifest(root))


def test_domain_file_that_is_neither_critical_nor_deferred_fails_naming_the_evidence(tmp_path):
    root = make_repo(tmp_path, files={"tests/unit/test_risk_a.py": PLAIN, "tests/unit/test_new.py": RISK_IMPORT})
    found = findings(root)
    assert any(
        "tests/unit/test_new.py" in line
        and "imports " + pkg("risk") in line
        and "neither critical nor deferred" in line
        for line in found
    )


def test_new_test_file_matching_only_a_domain_name_pattern_fails(tmp_path):
    root = make_repo(tmp_path, files={"tests/unit/test_risk_a.py": PLAIN, "tests/unit/test_risk_new.py": PLAIN})
    assert any("test_risk_new.py" in line and "name matches *risk*" in line for line in findings(root))


def test_new_test_file_under_a_domain_directory_fails(tmp_path):
    root = make_repo(tmp_path, files={"tests/unit/test_risk_a.py": PLAIN, "tests/unit/order/test_fresh.py": PLAIN})
    assert any("tests/unit/order/test_fresh.py" in line and "under tests/unit/order" in line for line in findings(root))


def test_test_file_outside_every_domain_needs_no_classification(tmp_path):
    root = make_repo(tmp_path, files={"tests/unit/test_risk_a.py": PLAIN, "tests/unit/test_other.py": PLAIN})
    assert findings(root) == []


def test_deferred_file_with_a_reason_counts_as_classified(tmp_path):
    manifest = (
        MANIFEST_TEXT
        + '\n[[deferred]]\nreason = "kernel compile makes this file too slow here"\nfiles = ["tests/unit/test_risk_b.py"]\n'
    )
    root = make_repo(tmp_path, manifest, {"tests/unit/test_risk_a.py": PLAIN, "tests/unit/test_risk_b.py": PLAIN})
    assert findings(root) == []


def test_deferred_entry_without_a_reason_is_rejected(tmp_path):
    manifest = MANIFEST_TEXT + '\n[[deferred]]\nreason = "slow"\nfiles = ["tests/unit/test_risk_b.py"]\n'
    root = make_repo(tmp_path, manifest, {"tests/unit/test_risk_a.py": PLAIN})
    with pytest.raises(ct.ManifestError, match="reason"):
        ct.load_manifest(root)


def test_deferred_file_in_no_domain_is_stale_and_fails(tmp_path):
    manifest = (
        MANIFEST_TEXT
        + '\n[[deferred]]\nreason = "kernel compile makes this file too slow here"\nfiles = ["tests/unit/test_other.py"]\n'
    )
    root = make_repo(tmp_path, manifest, {"tests/unit/test_risk_a.py": PLAIN, "tests/unit/test_other.py": PLAIN})
    assert any("test_other.py" in line and "in no domain" in line for line in findings(root))


def test_file_both_critical_and_deferred_fails(tmp_path):
    manifest = (
        MANIFEST_TEXT
        + '\n[[deferred]]\nreason = "kernel compile makes this file too slow here"\nfiles = ["tests/unit/test_risk_a.py"]\n'
    )
    root = make_repo(tmp_path, manifest, {"tests/unit/test_risk_a.py": PLAIN})
    assert any("both critical and deferred" in line for line in findings(root))


def test_critical_file_missing_from_disk_fails(tmp_path):
    root = make_repo(tmp_path, files={"tests/unit/test_other.py": PLAIN})
    assert any("test_risk_a.py" in line and "not a unit test file pytest collects" in line for line in findings(root))


def test_empty_critical_list_fails_instead_of_testing_nothing(tmp_path):
    manifest = MANIFEST_TEXT.replace('files = ["tests/unit/test_risk_a.py"]', "files = []")
    root = make_repo(tmp_path, manifest, {"tests/unit/test_other.py": PLAIN})
    assert any("would test nothing" in line for line in findings(root))


def test_weight_for_a_file_that_is_not_critical_fails(tmp_path):
    manifest = MANIFEST_TEXT + '\n[weights]\n"tests/unit/test_other.py" = 3.0\n'
    root = make_repo(tmp_path, manifest, {"tests/unit/test_risk_a.py": PLAIN, "tests/unit/test_other.py": PLAIN})
    assert any("weights.tests/unit/test_other.py" in line for line in findings(root))


def test_directory_pytest_never_recurses_into_is_not_part_of_the_domain(tmp_path):
    pyproject = '[tool.pytest.ini_options]\nnorecursedirs = ["research"]\n'
    root = make_repo(
        tmp_path,
        files={"tests/unit/test_risk_a.py": PLAIN, "tests/unit/research/test_risk_hidden.py": PLAIN},
        pyproject=pyproject,
    )
    assert findings(root) == []


def test_test_file_that_does_not_parse_is_reported(tmp_path):
    root = make_repo(tmp_path, files={"tests/unit/test_risk_a.py": PLAIN, "tests/unit/test_broken.py": "def (:\n"})
    assert any("test_broken.py" in line and "cannot parse" in line for line in findings(root))


def test_source_references_find_imports_and_patch_target_strings_only_under_the_package():
    source = (
        "import hft_platform.order.adapter\n"
        "from hft_platform.risk import storm_guard\n"
        "import json\n"
        "from other import thing\n"
        "target = 'hft_platform.execution.positions.PositionStore'\n"
        "text = 'not hft_platform.risk here'\n"
    )
    refs = ct.source_references(source)
    assert refs == {
        pkg("order", "adapter"),
        pkg("risk"),
        pkg("risk", "storm_guard"),
        pkg("execution", "positions", "PositionStore"),
    }


def test_package_match_requires_a_dotted_boundary():
    domain = ct.Domain("risk", (pkg("risk"),), (), ())
    assert ct.domain_evidence("tests/unit/test_x.py", {pkg("riskless")}, domain) == []
    assert ct.domain_evidence("tests/unit/test_x.py", {pkg("risk", "engine")}, domain) == [
        "imports " + pkg("risk", "engine")
    ]


def test_manifest_without_domains_is_rejected():
    with pytest.raises(ct.ManifestError, match="domains"):
        ct.parse_manifest({"critical": {"files": ["a"]}})


def test_domain_with_no_evidence_rule_is_rejected():
    with pytest.raises(ct.ManifestError, match="at least one"):
        ct.parse_manifest({"domains": {"risk": {}}, "critical": {"files": ["a"]}})


@pytest.mark.parametrize("bad", [0, -1.5, True, "3"])
def test_weight_must_be_a_positive_number(bad):
    with pytest.raises(ct.ManifestError, match="weights"):
        ct.parse_manifest({"domains": {"r": {"names": ["*"]}}, "critical": {"files": ["a"]}, "weights": {"a": bad}})


def test_shards_cover_every_file_exactly_once():
    files = [f"tests/unit/test_{n}.py" for n in range(23)]
    shards = ct.shard_files(files, {}, 5)
    assert sorted(path for shard in shards for path in shard) == sorted(files)
    assert len(shards) == 5


def test_shard_assignment_is_deterministic():
    files = [f"tests/unit/test_{n}.py" for n in range(23)]
    weights = {files[3]: 9.0, files[7]: 4.0}
    assert ct.shard_files(files, weights, 4) == ct.shard_files(list(reversed(files)), weights, 4)


def test_heavy_file_gets_a_shard_to_itself_when_it_outweighs_the_rest():
    files = ["tests/unit/test_heavy.py", "tests/unit/test_a.py", "tests/unit/test_b.py", "tests/unit/test_c.py"]
    shards = ct.shard_files(files, {"tests/unit/test_heavy.py": 100.0}, 2)
    assert ["tests/unit/test_heavy.py"] in shards


def test_shard_count_below_one_is_refused():
    with pytest.raises(ValueError, match="at least 1"):
        ct.shard_files(["a"], {}, 0)


@pytest.mark.parametrize("text", ["0/5", "6/5", "1/0", "x", "1-5", "1/5/9"])
def test_malformed_shard_is_refused(text):
    with pytest.raises(argparse.ArgumentTypeError):
        ct.parse_shard(text)


def test_well_formed_shard_is_parsed():
    assert ct.parse_shard("2/5") == (2, 5)


def test_select_refuses_a_shard_with_no_files(tmp_path):
    root = make_repo(tmp_path, files={"tests/unit/test_risk_a.py": PLAIN})
    with pytest.raises(ct.ManifestError, match="empty"):
        ct.select_shard(root, ct.load_manifest(root), 2, 2)


def test_select_refuses_a_critical_file_that_is_gone(tmp_path):
    root = make_repo(tmp_path, files={"tests/unit/test_other.py": PLAIN})
    with pytest.raises(ct.ManifestError, match="missing on disk"):
        ct.select_shard(root, ct.load_manifest(root), 1, 1)


def summary(tests=1, passed=1, ran=("tests/unit/test_a.py",)):
    return json.dumps({"tests": tests, "passed": passed, "ran": list(ran)})


def test_read_outcomes_returns_counts_and_the_files_that_ran():
    outcomes = ct.read_outcomes(summary(tests=3, passed=2, ran=("tests/unit/test_a.py", "tests/unit/test_b.py")))
    assert (outcomes.tests, outcomes.passed) == (3, 2)
    assert outcomes.ran == {"tests/unit/test_a.py", "tests/unit/test_b.py"}


def test_file_that_did_not_run_a_test_body_is_reported():
    idle = ct.files_without_tests(["tests/unit/test_a.py", "tests/unit/test_b.py"], frozenset({"tests/unit/test_a.py"}))
    assert idle == ["tests/unit/test_b.py"]


def test_similarly_named_file_does_not_stand_in_for_a_listed_one():
    assert ct.files_without_tests(["tests/unit/test_a.py"], frozenset({"tests/unit/test_ab.py"})) == [
        "tests/unit/test_a.py"
    ]


class FakeRunner:
    def __init__(self, exit_code, report=None):
        self.exit_code = exit_code
        self.report = report
        self.command = None
        self.listed = None

    def __call__(self, command):
        self.command = list(command)
        option = next(part for part in command if part.startswith(ct.SUMMARY_OPTION + "="))
        listing = next(part for part in command if part.startswith(ct.FILES_OPTION + "="))
        self.listed = Path(listing.split("=", 1)[1]).read_text().split()
        if self.report is not None:
            Path(option.split("=", 1)[1]).write_text(self.report)
        return self.exit_code


FILES = ["tests/unit/test_a.py"]
PASSING = summary()


def test_run_passes_when_pytest_passes_and_every_file_ran(tmp_path):
    runner = FakeRunner(0, PASSING)
    code, message = ct.run_shard(FILES, "2", runner, tmp_path)
    assert code == ct.EXIT_OK
    assert "1 passed of 1 collected" in message


def test_run_builds_a_coverage_free_directory_run_with_the_selection_plugin(tmp_path):
    runner = FakeRunner(0, PASSING)
    ct.run_shard(FILES, "2", runner, tmp_path)
    assert "--no-cov" in runner.command
    assert runner.command[-1] == "tests/unit"
    assert ct.PLUGIN_MODULE in runner.command
    assert runner.listed == FILES
    assert runner.command[runner.command.index("-n") + 1] == "2"


def test_run_returns_the_pytest_failure_code(tmp_path):
    code, message = ct.run_shard(FILES, "2", FakeRunner(1, PASSING), tmp_path)
    assert code == 1
    assert "exited 1" in message


def test_run_fails_when_pytest_collected_nothing(tmp_path):
    code, _ = ct.run_shard(FILES, "2", FakeRunner(5), tmp_path)
    assert code == 5


def test_run_fails_when_the_report_says_zero_tests_even_if_pytest_exits_zero(tmp_path):
    code, message = ct.run_shard(FILES, "2", FakeRunner(0, summary(tests=0, passed=0, ran=())), tmp_path)
    assert code == ct.EXIT_FINDINGS
    assert "zero is a failure" in message


def test_run_fails_when_every_test_was_skipped(tmp_path):
    report = summary(tests=1, passed=0, ran=())
    code, message = ct.run_shard(FILES, "2", FakeRunner(0, report), tmp_path)
    assert code == ct.EXIT_FINDINGS
    assert "zero is a failure" in message


def test_run_fails_when_there_is_no_readable_report(tmp_path):
    code, message = ct.run_shard(FILES, "2", FakeRunner(0), tmp_path)
    assert code == ct.EXIT_FINDINGS
    assert "cannot be trusted" in message


def test_run_fails_when_a_listed_file_ran_no_test(tmp_path):
    code, message = ct.run_shard(
        ["tests/unit/test_a.py", "tests/unit/test_gone.py"], "2", FakeRunner(0, summary()), tmp_path
    )
    assert code == ct.EXIT_FINDINGS
    assert "tests/unit/test_gone.py" in message


def pytest_project(tmp_path, listed):
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    unit = tmp_path / "tests" / "unit"
    (unit / "other").mkdir(parents=True)
    (unit / "test_listed.py").write_text("def test_listed():\n    assert True\n")
    (unit / "test_unlisted.py").write_text("def test_unlisted():\n    raise AssertionError('must not run')\n")
    (unit / "other" / "test_pruned.py").write_text("raise RuntimeError('must not be imported')\n")
    listing = tmp_path / "list.txt"
    listing.write_text("\n".join(listed) + "\n")
    return listing


def run_pytest(tmp_path, listing, *extra):
    env = {"PYTHONPATH": str(ROOT), "PATH": "/usr/bin:/bin"}
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-p",
            ct.PLUGIN_MODULE,
            f"{ct.FILES_OPTION}={listing}",
            *extra,
            "tests/unit",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_plugin_collects_only_the_listed_files_and_never_imports_the_rest(tmp_path):
    listing = pytest_project(tmp_path, ["tests/unit/test_listed.py"])
    result = run_pytest(tmp_path, listing)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout


def test_plugin_summary_counts_passes_and_names_only_files_whose_test_body_ran(tmp_path):
    listing = pytest_project(
        tmp_path, ["tests/unit/test_listed.py", "tests/unit/test_skipped.py", "tests/unit/test_expected_failure.py"]
    )
    unit = tmp_path / "tests" / "unit"
    (unit / "test_skipped.py").write_text(
        "import pytest\n\n\n@pytest.mark.skip(reason='x')\ndef test_skipped():\n    assert True\n"
    )
    (unit / "test_expected_failure.py").write_text(
        "import pytest\n\n\n@pytest.mark.xfail\ndef test_known_gap():\n    assert False\n"
    )
    target = tmp_path / "summary.json"
    result = run_pytest(tmp_path, listing, f"{ct.SUMMARY_OPTION}={target}")
    assert result.returncode == 0, result.stdout + result.stderr
    outcomes = ct.read_outcomes(target.read_text())
    assert (outcomes.tests, outcomes.passed) == (3, 1)
    assert outcomes.ran == {"tests/unit/test_listed.py", "tests/unit/test_expected_failure.py"}


def test_plugin_summary_leaves_a_module_level_skip_out_of_the_files_that_ran(tmp_path):
    listing = pytest_project(tmp_path, ["tests/unit/test_listed.py", "tests/unit/test_module_skip.py"])
    (tmp_path / "tests" / "unit" / "test_module_skip.py").write_text(
        "import pytest\n\npytest.importorskip('not_a_real_module_xyz')\n"
    )
    target = tmp_path / "summary.json"
    run_pytest(tmp_path, listing, f"{ct.SUMMARY_OPTION}={target}")
    assert ct.read_outcomes(target.read_text()).ran == {"tests/unit/test_listed.py"}


def test_plugin_summary_is_correct_under_xdist(tmp_path):
    listing = pytest_project(tmp_path, ["tests/unit/test_listed.py"])
    target = tmp_path / "summary.json"
    result = run_pytest(tmp_path, listing, f"{ct.SUMMARY_OPTION}={target}", "-n", "2")
    assert result.returncode == 0, result.stdout + result.stderr
    assert ct.read_outcomes(target.read_text()).passed == 1


def test_plugin_with_an_empty_list_collects_nothing_and_fails(tmp_path):
    listing = pytest_project(tmp_path, [])
    result = run_pytest(tmp_path, listing)
    assert result.returncode == 5
    assert "no tests ran" in result.stdout


def test_plugin_fails_when_the_list_file_is_missing(tmp_path):
    pytest_project(tmp_path, ["tests/unit/test_listed.py"])
    result = run_pytest(tmp_path, tmp_path / "absent.txt")
    assert result.returncode != 0


def test_main_check_reports_findings_and_exit_one(tmp_path, monkeypatch, capsys):
    root = make_repo(tmp_path, files={"tests/unit/test_risk_a.py": PLAIN, "tests/unit/test_new.py": RISK_IMPORT})
    monkeypatch.setattr(ct, "ROOT", root)
    assert ct.main(["check"]) == ct.EXIT_FINDINGS
    assert "tests/unit/test_new.py" in capsys.readouterr().out


def test_main_check_passes_on_a_classified_tree(tmp_path, monkeypatch, capsys):
    root = make_repo(tmp_path, files={"tests/unit/test_risk_a.py": PLAIN})
    monkeypatch.setattr(ct, "ROOT", root)
    assert ct.main(["check"]) == ct.EXIT_OK
    assert capsys.readouterr().out.startswith("OK: 1 critical files")


def test_main_with_a_missing_manifest_is_an_environment_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ct, "ROOT", tmp_path)
    assert ct.main(["check"]) == ct.EXIT_USAGE
    assert "cannot read" in capsys.readouterr().err


def test_main_select_prints_the_shard_files(tmp_path, monkeypatch, capsys):
    root = make_repo(tmp_path, files={"tests/unit/test_risk_a.py": PLAIN})
    monkeypatch.setattr(ct, "ROOT", root)
    assert ct.main(["select", "--shard", "1/1"]) == ct.EXIT_OK
    assert capsys.readouterr().out.split() == ["tests/unit/test_risk_a.py"]


def test_unknown_flag_exits_two():
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/critical_tests.py"), "--no-such-flag"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2


REPO_MANIFEST = ct.load_manifest(ROOT)


@pytest.mark.timeout(60)
def test_repository_manifest_classifies_every_domain_test_file():
    assert ct.problems(ROOT, REPO_MANIFEST) == []


def test_repository_manifest_covers_each_named_money_safety_domain():
    names = {domain.name for domain in REPO_MANIFEST.domains}
    assert {"risk", "order", "execution", "gateway", "storm_guard", "position", "price_conversion"} <= names


def test_every_shard_of_the_repository_manifest_has_files_and_together_they_are_the_critical_set():
    shards = ct.shard_files(REPO_MANIFEST.critical, REPO_MANIFEST.weights, 5)
    assert all(shards)
    assert sorted(path for shard in shards for path in shard) == sorted(REPO_MANIFEST.critical)


def test_deferred_files_are_not_in_the_critical_set():
    assert not set(REPO_MANIFEST.deferred) & set(REPO_MANIFEST.critical)


def test_manifest_parses_as_json_compatible_weights():
    assert json.dumps(dict(REPO_MANIFEST.weights))


WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
SHARD_JOB = WORKFLOW["jobs"]["critical-tests-shard"]


def test_workflow_matrix_runs_every_shard_of_the_declared_count():
    declared = SHARD_JOB["env"]["CRITICAL_SHARD"]
    count = int(declared.rsplit("/", 1)[1])
    assert declared == "${{ matrix.shard }}/" + str(count)
    assert SHARD_JOB["strategy"]["matrix"]["shard"] == list(range(1, count + 1))


def test_workflow_shard_job_runs_make_test_critical_after_a_dependency_install():
    steps = SHARD_JOB["steps"]
    assert [step.get("run") for step in steps if "run" in step] == ["make test-critical"]
    assert any(step.get("uses") == "./.github/actions/setup-python-uv" for step in steps)


def test_workflow_aggregate_job_fails_unless_every_shard_succeeded():
    aggregate = WORKFLOW["jobs"]["critical-tests"]
    assert aggregate["needs"] == "critical-tests-shard"
    assert aggregate["name"] == "⚡ Critical Tests"
    assert aggregate["if"] == "${{ always() }}"
    step = aggregate["steps"][0]
    assert step["env"]["SHARDS_RESULT"] == "${{ needs.critical-tests-shard.result }}"
    assert step["run"] == 'test "$SHARDS_RESULT" = "success"'


@pytest.mark.parametrize(
    ("shards_result", "passes"),
    [("success", True), ("failure", False), ("cancelled", False), ("skipped", False), ("", False)],
)
def test_workflow_aggregate_step_passes_only_when_every_shard_succeeded(shards_result, passes):
    step = WORKFLOW["jobs"]["critical-tests"]["steps"][0]
    done = subprocess.run(["sh", "-c", step["run"]], env={"SHARDS_RESULT": shards_result}, capture_output=True)
    assert (done.returncode == 0) is passes


def test_workflow_keeps_the_full_suite_job_name_and_independence():
    full = WORKFLOW["jobs"]["test"]
    assert full["name"] == "🧪 Tests & Coverage"
    assert "needs" not in full
