"""CI-parity gate: pr-ready must reach every make target CI runs on a pull request.

PR #764 was green under `make ci` and red in CI on integration tests, alert-rules-test and the perf gate, because
CI ran make targets that ci never touched. These tests hold scripts/check_ci_local_parity.py to rejecting that
class of gap and accepting the legitimate shapes (allowlisted, prerequisite chain, recursive $(MAKE)).
"""

import importlib.util
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/check_ci_local_parity.py"
HAS_MAKE = Path("/usr/bin/make").exists() or Path("/bin/make").exists()


def _load():
    spec = importlib.util.spec_from_file_location("check_ci_local_parity", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["check_ci_local_parity"] = mod
    spec.loader.exec_module(mod)
    return mod


parity = _load()

GOOD_REASON = "needs a Docker daemon and registry access that this runner image does not provide"

WORKFLOW = """\
name: CI
on:
  push:
    branches: [main]
  pull_request:
    branches: [main]
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Lint
        run: make lint
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Unit tests
        run: make unit
  integration:
    runs-on: ubuntu-latest
    needs: test
    steps:
      - name: Integration tests
        run: make integration
"""


def _makefile(pr_ready_line: str = "pr-ready: ci unit integration pr-ready-skipped", extra: str = "") -> str:
    return (
        ".PHONY: pr-ready ci lint unit integration\n"
        "lint: ## lint\n\techo lint\n"
        "unit:\n\techo unit\n"
        "integration:\n\techo integration\n"
        "ci: lint\n"
        f"{pr_ready_line}\n"
        "pr-ready-skipped:\n\tpython scripts/check_ci_local_parity.py --report-skipped\n" + extra
    )


def _argv(tmp_path: Path, workflow: str = WORKFLOW, makefile: str | None = None, allowlist: str = "") -> list[str]:
    (tmp_path / "ci.yml").write_text(workflow)
    (tmp_path / "Makefile").write_text(_makefile() if makefile is None else makefile)
    (tmp_path / "allow.toml").write_text(allowlist)
    return [
        "--workflow",
        str(tmp_path / "ci.yml"),
        "--makefile",
        str(tmp_path / "Makefile"),
        "--allowlist",
        str(tmp_path / "allow.toml"),
    ]


def _allow(target: str, reason: str = GOOD_REASON) -> str:
    return f'[skip.{target}]\nreason = "{reason}"\n'


def _real_argv(makefile: Path | None = None) -> list[str]:
    return [
        "--workflow",
        str(ROOT / ".github/workflows/ci.yml"),
        "--makefile",
        str(makefile or ROOT / "Makefile"),
        "--allowlist",
        str(ROOT / "scripts/ci_local_parity_allowlist.toml"),
    ]


def test_checker_accepts_a_matching_ci_and_pr_ready_pair(tmp_path, capsys):
    assert parity.main(_argv(tmp_path)) == 0
    out = capsys.readouterr().out
    assert "OK - 3 make targets run on pull requests, 3 reached by make pr-ready, 0 allowlisted" in out


def test_checker_rejects_a_ci_target_missing_from_pr_ready(tmp_path, capsys):
    argv = _argv(tmp_path, makefile=_makefile("pr-ready: ci unit pr-ready-skipped"))
    assert parity.main(argv) == 1
    out = capsys.readouterr().out
    assert "CI runs make integration (job integration, step Integration tests)" in out
    assert "never reaches it" in out


def test_checker_reports_every_missing_target_not_just_the_first(tmp_path, capsys):
    argv = _argv(tmp_path, makefile=_makefile("pr-ready: lint pr-ready-skipped"))
    assert parity.main(argv) == 1
    out = capsys.readouterr().out
    assert "make unit " in out
    assert "make integration " in out


def test_checker_follows_prerequisite_chains_and_recursive_make_calls(tmp_path):
    makefile = _makefile(
        "pr-ready: ci group pr-ready-skipped",
        "group: unit\n\t@$(MAKE) --no-print-directory -k $(SUB)\nSUB := integration\n",
    )
    assert parity.main(_argv(tmp_path, makefile=makefile)) == 0


def test_checker_resolves_variables_in_prerequisites(tmp_path):
    makefile = _makefile("pr-ready: ci $(TESTS) pr-ready-skipped", "TESTS := unit integration\n")
    assert parity.main(_argv(tmp_path, makefile=makefile)) == 0


def test_checker_rejects_an_unresolvable_prerequisite_instead_of_guessing(tmp_path, capsys):
    makefile = _makefile("pr-ready: ci unit integration $(UNDEFINED) pr-ready-skipped")
    assert parity.main(_argv(tmp_path, makefile=makefile)) == 1
    assert "cannot resolve prerequisite" in capsys.readouterr().out


def test_checker_does_not_count_a_make_word_inside_an_echo_as_reaching_a_target(tmp_path, capsys):
    makefile = _makefile(
        "pr-ready: ci unit pr-ready-skipped hint",
        'hint:\n\t@echo "run $(MAKE) integration yourself"\n',
    )
    assert parity.main(_argv(tmp_path, makefile=makefile)) == 1
    assert "make integration " in capsys.readouterr().out


def test_checker_accepts_a_target_pr_ready_skips_when_the_allowlist_gives_a_reason(tmp_path, capsys):
    argv = _argv(tmp_path, makefile=_makefile("pr-ready: ci unit pr-ready-skipped"), allowlist=_allow("integration"))
    assert parity.main(argv) == 0
    assert "1 allowlisted" in capsys.readouterr().out


@pytest.mark.parametrize(
    "allowlist",
    [
        '[skip.integration]\nnote = "no reason key at all"\n',
        '[skip.integration]\nreason = ""\n',
        '[skip.integration]\nreason = "   "\n',
        '[skip.integration]\nreason = "todo"\n',
        'skip.integration = "a bare string is not a table with a reason"\n',
    ],
)
def test_checker_rejects_an_allowlist_entry_without_a_real_reason(tmp_path, capsys, allowlist):
    argv = _argv(tmp_path, makefile=_makefile("pr-ready: ci unit pr-ready-skipped"), allowlist=allowlist)
    assert parity.main(argv) == 1
    assert "allowlist entry 'integration' needs a reason" in capsys.readouterr().out


def test_checker_rejects_a_stale_allowlist_entry_for_a_target_ci_does_not_run(tmp_path, capsys):
    argv = _argv(tmp_path, allowlist=_allow("perf-gate-recorder-io"))
    assert parity.main(argv) == 1
    assert "allowlist entry 'perf-gate-recorder-io' is stale" in capsys.readouterr().out


def test_checker_rejects_an_allowlist_entry_for_a_target_pr_ready_runs(tmp_path, capsys):
    argv = _argv(tmp_path, allowlist=_allow("integration"))
    assert parity.main(argv) == 1
    assert "allowlist entry 'integration' is wrong" in capsys.readouterr().out


def test_checker_rejects_a_pr_ready_that_never_prints_the_skipped_lines(tmp_path, capsys):
    makefile = _makefile("pr-ready: ci unit integration").replace(
        "python scripts/check_ci_local_parity.py --report-skipped", "echo nothing"
    )
    assert parity.main(_argv(tmp_path, makefile=makefile)) == 1
    assert "never runs check_ci_local_parity.py --report-skipped" in capsys.readouterr().out


def test_checker_rejects_a_ci_target_the_makefile_does_not_define(tmp_path, capsys):
    workflow = WORKFLOW + "      - name: Ghost\n        run: make ghost-target\n"
    assert parity.main(_argv(tmp_path, workflow=workflow)) == 1
    assert "defines no such target" in capsys.readouterr().out


def test_checker_rejects_a_makefile_without_the_pr_ready_target(tmp_path, capsys):
    makefile = _makefile().replace("pr-ready:", "pr-never:")
    assert parity.main(_argv(tmp_path, makefile=makefile)) == 1
    assert "defines no pr-ready target" in capsys.readouterr().out


def test_checker_rejects_a_workflow_that_does_not_run_on_pull_requests(tmp_path, capsys):
    workflow = WORKFLOW.replace("  pull_request:\n    branches: [main]\n", "")
    assert parity.main(_argv(tmp_path, workflow=workflow)) == 1
    assert "no pull_request trigger" in capsys.readouterr().out


def test_checker_ignores_jobs_and_steps_that_cannot_run_on_a_pull_request(tmp_path):
    workflow = (
        WORKFLOW
        + "  nightly:\n    if: github.event_name == 'schedule'\n    runs-on: ubuntu-latest\n    steps:\n"
        + "      - run: make nightly-only\n"
        + "  publish:\n    runs-on: ubuntu-latest\n    steps:\n"
        + "      - if: github.ref == 'refs/heads/main' && github.event_name == 'push'\n        run: make push-only\n"
    )
    assert parity.main(_argv(tmp_path, workflow=workflow)) == 0


def test_checker_counts_a_step_whose_condition_it_cannot_decide(tmp_path, capsys):
    workflow = WORKFLOW + (
        "      - name: Gated\n        if: steps.scope.outputs.run == 'true'\n        run: make gated-by-scope\n"
    )
    assert parity.main(_argv(tmp_path, workflow=workflow)) == 1
    assert "make gated-by-scope" in capsys.readouterr().out


def test_checker_rejects_a_make_invocation_it_cannot_read(tmp_path, capsys):
    workflow = WORKFLOW + "      - name: Dynamic\n        run: make $TARGET\n"
    assert parity.main(_argv(tmp_path, workflow=workflow)) == 1
    assert "cannot read make argument '$TARGET'" in capsys.readouterr().out


def test_checker_rejects_a_make_invocation_that_targets_another_makefile(tmp_path, capsys):
    workflow = WORKFLOW + "      - name: Other\n        run: make -C docs html\n"
    assert parity.main(_argv(tmp_path, workflow=workflow)) == 1
    assert "another makefile" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("line", "targets"),
    [
        ("make lint", ["lint"]),
        ("make dead-config-scan dead-metrics-scan", ["dead-config-scan", "dead-metrics-scan"]),
        ("make latency-gate-ci 2>&1 | tee latency_gate.log", ["latency-gate-ci"]),
        ('make coverage-markdown >> "$GITHUB_STEP_SUMMARY" || true', ["coverage-markdown"]),
        ("make -j4 -k unit VAR=1", ["unit"]),
        ("make --no-print-directory unit && make integration", ["unit", "integration"]),
        ("if ! make unit; then exit 1; fi", ["unit"]),
        ("FOO=bar make unit", ["unit"]),
        ("echo make-not-a-command && make unit", ["unit"]),
        ('echo "run make integration later"', []),
        ("uv run python -m make_like unit", []),
        ("# make commented-out", []),
    ],
)
def test_make_invocations_are_read_from_shell_lines(line, targets):
    assert [t for call in parity.make_calls(line) for t in call.targets] == targets


def test_make_invocations_inside_a_heredoc_body_are_not_read():
    script = "python - <<'PY'\nprint('x')\nmake in-heredoc\nPY\nmake after-heredoc\n"
    lines = parity.logical_lines(script)
    assert [t for line in lines for call in parity.make_calls(line) for t in call.targets] == ["after-heredoc"]


@pytest.mark.parametrize(
    ("condition", "may_run"),
    [
        ("github.event_name == 'pull_request'", True),
        ("github.event_name == 'schedule'", False),
        ("github.event_name != 'pull_request'", False),
        ("always()", True),
        ("${{ !cancelled() }}", True),
        ("steps.scope.outputs.run == 'true'", True),
        ("always() && steps.scope.outputs.run == 'true' && hashFiles('benchmark.json') != ''", True),
        ("github.ref == 'refs/heads/main' && github.event_name == 'push'", False),
        ("github.event_name == 'schedule' || inputs.run_recorder_drills", False),
        (
            "github.event_name == 'schedule' || (github.event_name == 'workflow_dispatch' && (inputs.a || inputs.b))",
            False,
        ),
        ("github.event_name == 'pull_request' || inputs.a", True),
        ("contains(github.event.pull_request.title, 'wip')", True),
        ("this is not an expression ((", True),
        (False, False),
        (True, True),
    ],
)
def test_job_conditions_are_evaluated_for_the_pull_request_event(condition, may_run):
    assert parity.condition_may_run(condition) is may_run


def test_real_ci_workflow_yields_the_pull_request_targets_and_not_the_nightly_ones():
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    found, problems = parity.ci_invocations(workflow)
    targets = {inv.target for inv in found}
    assert problems == []
    assert {"test-integration-ci", "alert-rules-test", "perf-gate-default", "coverage-domain", "lint"} <= targets
    assert {"perf-gate-recorder-io", "perf-gate-risk-heavy", "drill-gateway-wal-hardening"}.isdisjoint(targets)


def test_real_repo_files_pass_the_parity_gate(capsys):
    assert parity.main(_real_argv()) == 0, capsys.readouterr().out


@pytest.mark.parametrize(
    ("dropped", "expected"),
    [
        ("test-integration-ci", "test-integration-ci"),
        ("perf-gate-default", "perf-gate-default"),
        ("coverage-domain", "coverage-domain"),
        ("security-audit", "security-audit"),
        ("pr-ready-alert-rules", "alert-rules-test"),
    ],
)
def test_real_makefile_without_a_ci_target_in_pr_ready_is_rejected(tmp_path, capsys, dropped, expected):
    text = (ROOT / "Makefile").read_text()
    edited = re.sub(rf"^(pr-ready:[^\n]*?) {re.escape(dropped)}\b", r"\1", text, count=1, flags=re.MULTILINE)
    assert edited != text
    if dropped == "coverage-domain":
        # pr-ready also reaches the domain gate through ci. Prove that path
        # still works, then remove it too for the missing-target check.
        (tmp_path / "Makefile").write_text(edited)
        assert parity.main(_real_argv(tmp_path / "Makefile")) == 0
        indirect = "\t$(MAKE) coverage-domain\n"
        assert edited.count(indirect) == 1
        edited = edited.replace(indirect, "")
    (tmp_path / "Makefile").write_text(edited)
    assert parity.main(_real_argv(tmp_path / "Makefile")) == 1
    assert f"CI runs make {expected} " in capsys.readouterr().out


def test_report_skipped_prints_one_loud_line_per_allowlist_entry(tmp_path, capsys):
    allowlist = _allow("alpha-target") + _allow("beta-target", "needs a GPU the laptop does not have at all")
    (tmp_path / "allow.toml").write_text(allowlist)
    assert parity.main(["--report-skipped", "--allowlist", str(tmp_path / "allow.toml")]) == 0
    lines = capsys.readouterr().out.splitlines()
    skipped = [line for line in lines if line.startswith("!!! SKIPPED make ")]
    assert [line.split()[3] for line in skipped] == ["alpha-target", "beta-target"]
    assert any("SKIPS 2 target(s)" in line for line in lines)


def test_report_skipped_says_so_when_nothing_is_skipped(tmp_path, capsys):
    (tmp_path / "allow.toml").write_text("")
    assert parity.main(["--report-skipped", "--allowlist", str(tmp_path / "allow.toml")]) == 0
    assert "every make target CI runs on pull requests is run here" in capsys.readouterr().out


def test_report_skipped_refuses_an_allowlist_entry_without_a_reason(tmp_path, capsys):
    (tmp_path / "allow.toml").write_text('[skip.integration]\nreason = ""\n')
    assert parity.main(["--report-skipped", "--allowlist", str(tmp_path / "allow.toml")]) == 1
    assert "needs a reason" in capsys.readouterr().err


def test_real_allowlist_entries_all_carry_a_reason():
    allowed, problems = parity.load_allowlist(ROOT / "scripts/ci_local_parity_allowlist.toml")
    assert problems == []
    assert allowed
    assert all(len(reason) >= parity.MIN_REASON_CHARS for reason in allowed.values())


def test_cli_exit_codes_follow_the_gate_contract(tmp_path):
    def run(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args], cwd=ROOT, capture_output=True, text=True, timeout=60
        )

    assert run("--help").returncode == 0
    assert run("--no-such-flag-xyz").returncode == 2
    assert run("--workflow", str(tmp_path / "missing.yml")).returncode == 2
    assert run().returncode == 0


def test_cli_exit_is_two_when_the_workflow_is_not_yaml(tmp_path):
    assert parity.main(_argv(tmp_path, workflow="jobs: [unclosed\n")) == 2


def _run_pr_ready_alert_rules(tmp_path: Path, info_rc: int) -> tuple[subprocess.CompletedProcess, str]:
    makefile = "\n".join(line for line in (ROOT / "Makefile").read_text().splitlines() if line != "-include .env")
    (tmp_path / "Makefile").write_text(makefile + "\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text('#!/bin/sh\necho "$@" >> "$DOCKER_LOG"\n[ "$1" = info ] && exit "$DOCKER_INFO_RC"\nexit 0\n')
    docker.chmod(docker.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "docker.log"
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "DOCKER_LOG": str(log),
        "DOCKER_INFO_RC": str(info_rc),
        "HOME": str(tmp_path),
    }
    done = subprocess.run(
        ["make", "-C", str(tmp_path), "pr-ready-alert-rules"], env=env, capture_output=True, text=True, timeout=60
    )
    return done, log.read_text() if log.exists() else ""


@pytest.mark.skipif(not HAS_MAKE, reason="needs GNU make")
def test_pr_ready_alert_rules_prints_a_loud_skipped_line_without_a_docker_daemon(tmp_path):
    done, log = _run_pr_ready_alert_rules(tmp_path, info_rc=1)
    assert done.returncode == 0, done.stderr
    assert "!!! SKIPPED make alert-rules-test" in done.stdout
    assert "promtool" not in log


@pytest.mark.skipif(not HAS_MAKE, reason="needs GNU make")
def test_pr_ready_alert_rules_runs_promtool_when_a_docker_daemon_answers(tmp_path):
    done, log = _run_pr_ready_alert_rules(tmp_path, info_rc=0)
    assert done.returncode == 0, done.stderr
    assert "SKIPPED" not in done.stdout
    commands = [line for line in log.splitlines() if "--entrypoint promtool" in line]
    assert [line.split(" prom/prometheus:")[1].split()[1:3] for line in commands] == [
        ["check", "rules"],
        ["test", "rules"],
    ]


def test_make_check_reaches_every_blocking_gate_of_the_ci_lint_job():
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    lint = workflow["jobs"]["lint"]
    blocking = [step for step in lint["steps"] if not step.get("continue-on-error")]
    invocations, problems = parity.ci_invocations({"jobs": {"lint": {**lint, "steps": blocking}}})
    reached = parity.closure(parity.parse_makefile((ROOT / "Makefile").read_text(encoding="utf-8")), "check").targets
    too_slow_while_working = {"test-collection-check"}
    assert problems == []
    assert {call.target for call in invocations} - reached == too_slow_while_working


def test_make_recipes_run_only_tools_pinned_in_the_lock_file():
    recipes = [line for line in (ROOT / "Makefile").read_text(encoding="utf-8").splitlines() if line.startswith("\t")]
    assert [line.strip() for line in recipes if re.search(r"\buvx\b|\buv tool (run|install)\b", line)] == []


@pytest.mark.skipif(not HAS_MAKE, reason="needs make")
def test_conflict_marker_check_rejects_a_marker_and_accepts_clean_files(tmp_path):
    for name in ("src", "tests", "docs"):
        (tmp_path / name).mkdir()
    command = ["make", "-f", str(ROOT / "Makefile"), "conflict-marker-check"]
    assert subprocess.run(command, cwd=tmp_path, capture_output=True).returncode == 0
    (tmp_path / "docs/a.md").write_text("<" * 7 + " HEAD\n")
    assert subprocess.run(command, cwd=tmp_path, capture_output=True).returncode == 2
