"""The workflow pipefail check rejects a pipeline whose failure is swallowed and accepts the safe forms.

CI run 49147685826 logged "2 failed, 2 passed" for `make latency-gate-ci 2>&1 | tee latency_gate.log` and
the job was green: GitHub's default shell is `bash -e {0}`, so the pipeline's status was tee's.
"""

import importlib.util
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/check_workflow_pipefail.py"
SPEC = importlib.util.spec_from_file_location("check_workflow_pipefail", SCRIPT)
chk = importlib.util.module_from_spec(SPEC)
sys.modules["check_workflow_pipefail"] = chk
SPEC.loader.exec_module(chk)

LATENCY_STEP = "make latency-gate-ci 2>&1 | tee latency_gate.log"

REJECTED = {
    "latency_gate_form": LATENCY_STEP,
    "plain_pipe": "a | b",
    "pipe_without_spaces": "a|b",
    "pipe_then_newline_continuation": "make x 2>&1 \\\n  | tee x.log",
    "stderr_pipe": "a |& b",
    "pipe_in_command_substitution": "X=$(a | b)",
    "pipe_in_quoted_command_substitution": 'X="$(a | b)"',
    "pipe_in_backticks": "X=`a | b`",
    "pipe_in_subshell": "(a | b)",
    "pipe_in_process_substitution": "mapfile -t F < <(find . | sort)",
    "pipe_in_if_condition": "if find d | head -1 | grep -q .; then echo x; fi",
    "pipe_after_and": "a && b | c",
    "pipe_after_heredoc_command": "cat <<EOF\nbody\nEOF\na | b",
    "pipe_after_case_statement": "case $x in\n  a|b) echo y ;;\nesac\nc | d",
    "pipe_inside_case_body": "case $x in\n  a) c | d ;;\nesac",
    "pipefail_set_after_the_pipe": "a | b\nset -o pipefail",
    "pipefail_switched_off": "set -o pipefail\nset +o pipefail\na | b",
    "set_e_only": "set -e\na | b",
    "set_euo_without_pipefail": "set -euo\na | b",
    "pipefail_set_in_a_subshell_only": "(set -o pipefail; a | b)\nc | d",
    "pipefail_set_in_a_substitution_only": "X=$(set -o pipefail; a)\nb | c",
    "quoted_set_is_not_set": "'set' -o pipefail\na | b",
    "pipefail_mentioned_in_echo": "echo set -o pipefail\na | b",
    "pipefail_in_a_comment": "# set -o pipefail\na | b",
}

ACCEPTED = {
    "no_pipe": "make latency-gate-ci",
    "or_operator": "make x || true",
    "or_chain": "a || b || c",
    "or_in_double_bracket": "[[ -n $a || -n $b ]] && echo y",
    "pipe_in_single_quotes": "grep -E 'a|b' f",
    "pipe_in_double_quotes": 'echo "a | b"',
    "escaped_pipe": "grep a\\|b f",
    "pipe_in_comment": "# a | b\nmake x",
    "pipe_in_trailing_comment": "make x # a | b",
    "pipe_in_heredoc_body": "cat <<EOF > out\na | b\nEOF\nmake x",
    "pipe_in_quoted_heredoc_body": "cat <<'EOF'\n$(a | b)\nEOF",
    "pipe_in_tab_stripped_heredoc_body": "cat <<-EOF\n\ta | b\n\tEOF\nmake x",
    "pipe_in_here_string": "grep -q x <<< 'a | b'",
    "pipe_in_parameter_expansion": "echo ${x//a|b/c`}",
    "pipe_in_arithmetic": "echo $(( 1 | 2 ))",
    "pipe_in_case_pattern": "case $x in\n  a|b) echo y ;;\n  c|d|e) echo z ;;\nesac",
    "pipe_in_case_pattern_with_paren": "case $x in\n  (a|b) echo y ;;\nesac",
    "pipe_in_regex_match": "[[ $x =~ a|b ]] && echo y",
    "noclobber_redirect": "echo x >| out.txt",
    "expression_with_or": "echo ${{ github.ref == 'a' || github.ref == 'b' }}",
    "set_o_pipefail_first": "set -o pipefail\na | b",
    "set_eo_pipefail": "set -eo pipefail\na | b",
    "set_euo_pipefail": "set -euo pipefail\nmake x 2>&1 | tee x.log",
    "set_e_then_o_pipefail": "set -e -o pipefail\na | b",
    "set_xeuo_pipefail": "set -xeuo pipefail\na | b",
    "set_pipefail_on_one_line": "set -o pipefail; a | b",
    "set_pipefail_after_and": "cd d && set -o pipefail && a | b",
    "set_pipefail_after_then": "if true; then set -o pipefail; a | b; fi",
    "pipefail_set_before_subshell": "set -o pipefail\n(a | b)\nc | d",
    "pipefail_set_inside_a_subshell": "(set -o pipefail; a | b)",
    "pipefail_set_inside_a_substitution": "X=$(set -o pipefail; a | b)",
    "pipefail_restored": "set +o pipefail\nset -o pipefail\na | b",
}


def _workflow(steps: str, *, workflow_shell: str = "", job_shell: str = "", runs_on: str = "ubuntu-latest") -> str:
    def defaults(shell: str, indent: int) -> str:
        if not shell:
            return ""
        pad = " " * indent
        return f"{pad}defaults:\n{pad}  run:\n{pad}    shell: {shell}\n"

    return (
        "name: t\non: push\n"
        + defaults(workflow_shell, 0)
        + f"jobs:\n  j:\n    runs-on: {runs_on}\n"
        + defaults(job_shell, 4)
        + "    steps:\n"
        + textwrap.indent(textwrap.dedent(steps).strip("\n"), "      ")
        + "\n"
    )


def _literal_step(script: str, extra: str = "") -> str:
    body = textwrap.indent(script, "    ")
    return f"- name: s\n{textwrap.indent(extra, '  ')}  run: |\n{body}\n"


def _check(tmp_path: Path, text: str, name: str = "w.yml") -> tuple[int, list[str]]:
    path = tmp_path / name
    path.write_text(text)
    return chk.check_file(path)


@pytest.mark.parametrize("case", sorted(REJECTED))
def test_pipeline_without_pipefail_is_found(case):
    script = REJECTED[case]
    assert chk.pipe_offsets(script) != [], script


@pytest.mark.parametrize("case", sorted(ACCEPTED))
def test_safe_script_has_no_unguarded_pipeline(case):
    script = ACCEPTED[case].replace("${x//a|b/c`}", "${x//a|b/c}")
    assert chk.pipe_offsets(script) == [], script


def test_every_pipe_on_a_line_is_found_not_only_the_first():
    assert len(chk.pipe_offsets("a | b | c")) == 2


def test_guaranteed_shell_accepts_what_an_unset_shell_rejects():
    assert chk.pipe_offsets(LATENCY_STEP, guaranteed=True) == []
    assert chk.pipe_offsets(LATENCY_STEP, guaranteed=False) != []


def test_set_plus_o_pipefail_turns_a_guaranteed_shell_off():
    assert chk.pipe_offsets("set +o pipefail\na | b", guaranteed=True) != []


@pytest.mark.parametrize(
    ("shell", "runs_on", "expected"),
    [
        (None, "ubuntu-latest", False),
        (None, None, False),
        (None, "windows-latest", None),
        ("bash", "ubuntu-latest", True),
        ("bash -eo pipefail {0}", None, True),
        ("bash --noprofile --norc -eo pipefail {0}", None, True),
        ("bash -e -o pipefail {0}", None, True),
        ("/usr/bin/bash -eo pipefail {0}", None, True),
        ("bash -e {0}", None, False),
        ("bash -eu {0}", None, False),
        ("sh", None, False),
        ("sh -e {0}", None, False),
        ("sh -eo pipefail {0}", None, True),
        ("${{ matrix.shell }}", None, False),
        ("${{ matrix.shell }} -eo pipefail {0}", None, False),
        ("pwsh", None, None),
        ("powershell", None, None),
        ("cmd", None, None),
        ("python", None, None),
        ("", None, False),
    ],
)
def test_effective_shell_pipefail_verdict(shell, runs_on, expected):
    assert chk.shell_guarantees_pipefail(shell, runs_on) is expected


def test_latency_gate_workflow_form_is_rejected(tmp_path):
    steps = f"- name: Run latency regression benchmarks\n  run: {LATENCY_STEP}\n"
    checked, findings = _check(tmp_path, _workflow(steps))
    assert checked == 1
    assert len(findings) == 1
    assert "pipeline runs without pipefail" in findings[0]
    assert "Run latency regression benchmarks" in findings[0]


@pytest.mark.parametrize(
    "workflow_shell",
    ["bash -eo pipefail {0}", "bash", "bash --noprofile --norc -eo pipefail {0}"],
)
def test_workflow_default_shell_with_pipefail_fixes_the_step(tmp_path, workflow_shell):
    steps = f"- name: g\n  run: {LATENCY_STEP}\n"
    assert _check(tmp_path, _workflow(steps, workflow_shell=workflow_shell)) == (1, [])


def test_job_default_shell_with_pipefail_fixes_the_step(tmp_path):
    steps = f"- name: g\n  run: {LATENCY_STEP}\n"
    assert _check(tmp_path, _workflow(steps, job_shell="bash -eo pipefail {0}")) == (1, [])


def test_step_shell_with_pipefail_fixes_the_step(tmp_path):
    steps = f"- name: g\n  shell: bash\n  run: {LATENCY_STEP}\n"
    assert _check(tmp_path, _workflow(steps)) == (1, [])


def test_set_pipefail_in_the_script_fixes_the_step(tmp_path):
    steps = _literal_step("set -euo pipefail\n" + LATENCY_STEP)
    assert _check(tmp_path, _workflow(steps)) == (1, [])


def test_step_shell_overrides_a_good_workflow_default(tmp_path):
    steps = f"- name: g\n  shell: bash -e {{0}}\n  run: {LATENCY_STEP}\n"
    checked, findings = _check(tmp_path, _workflow(steps, workflow_shell="bash -eo pipefail {0}"))
    assert checked == 1
    assert len(findings) == 1


def test_job_shell_overrides_a_good_workflow_default(tmp_path):
    steps = f"- name: g\n  run: {LATENCY_STEP}\n"
    checked, findings = _check(
        tmp_path, _workflow(steps, workflow_shell="bash -eo pipefail {0}", job_shell="sh -e {0}")
    )
    assert checked == 1
    assert len(findings) == 1


def test_job_default_without_pipefail_does_not_inherit_the_workflow_default(tmp_path):
    steps = f"- name: g\n  run: {LATENCY_STEP}\n"
    checked, findings = _check(tmp_path, _workflow(steps, workflow_shell="bash", job_shell="bash -e {0}"))
    assert checked == 1
    assert len(findings) == 1


def test_expression_shell_is_not_trusted(tmp_path):
    steps = f"- name: g\n  shell: ${{ matrix.shell }}\n  run: {LATENCY_STEP}\n"
    _, findings = _check(tmp_path, _workflow(steps))
    assert len(findings) == 1


def test_windows_runner_without_shell_is_skipped(tmp_path):
    steps = "- name: g\n  run: a | b\n"
    assert _check(tmp_path, _workflow(steps, runs_on="windows-latest")) == (1, [])


def test_windows_runner_with_bash_shell_still_needs_pipefail(tmp_path):
    steps = "- name: g\n  shell: bash -e {0}\n  run: a | b\n"
    _, findings = _check(tmp_path, _workflow(steps, runs_on="windows-latest"))
    assert len(findings) == 1


def test_powershell_step_is_skipped(tmp_path):
    steps = "- name: g\n  shell: pwsh\n  run: Get-ChildItem | Select-Object -First 1\n"
    assert _check(tmp_path, _workflow(steps)) == (1, [])


def test_steps_without_run_are_not_counted(tmp_path):
    steps = "- uses: actions/checkout@v4\n- name: g\n  run: make x\n"
    assert _check(tmp_path, _workflow(steps)) == (1, [])


def test_expression_or_in_a_run_step_is_not_a_pipe(tmp_path):
    steps = "- name: g\n  run: echo ${{ github.head_ref || github.ref_name }}\n"
    assert _check(tmp_path, _workflow(steps)) == (1, [])


def test_finding_names_the_yaml_line_of_the_pipe_in_a_block_scalar(tmp_path):
    steps = _literal_step("echo start\nmake x \\\n  2>&1 | tee x.log\necho done")
    _, findings = _check(tmp_path, _workflow(steps))
    text = (tmp_path / "w.yml").read_text().splitlines()
    assert len(findings) == 1
    line_no = int(findings[0].split(":")[1])
    assert "| tee x.log" in text[line_no - 1]


def test_finding_names_the_yaml_line_of_a_single_line_run(tmp_path):
    steps = f"- name: g\n  run: {LATENCY_STEP}\n"
    _, findings = _check(tmp_path, _workflow(steps))
    line_no = int(findings[0].split(":")[1])
    assert "latency-gate-ci" in (tmp_path / "w.yml").read_text().splitlines()[line_no - 1]


def test_two_pipes_on_one_line_are_one_finding(tmp_path):
    steps = _literal_step("a | b | c")
    _, findings = _check(tmp_path, _workflow(steps))
    assert len(findings) == 1


def test_pipe_in_a_later_step_is_found_when_an_earlier_step_sets_pipefail(tmp_path):
    steps = _literal_step("set -o pipefail\na | b") + _literal_step("c | d")
    checked, findings = _check(tmp_path, _workflow(steps))
    assert checked == 2
    assert len(findings) == 1
    assert "step 2" in findings[0]


def test_composite_action_shell_bash_is_accepted(tmp_path):
    text = "name: a\nruns:\n  using: composite\n  steps:\n    - shell: bash\n      run: a | b\n"
    assert _check(tmp_path, text, "action.yml") == (1, [])


def test_composite_action_shell_sh_is_rejected(tmp_path):
    text = "name: a\nruns:\n  using: composite\n  steps:\n    - shell: sh\n      run: a | b\n"
    checked, findings = _check(tmp_path, text, "action.yml")
    assert checked == 1
    assert len(findings) == 1
    assert "composite step 1" in findings[0]


def test_main_exits_1_and_names_the_step_for_the_latency_gate_form(tmp_path, capsys):
    path = tmp_path / "ci.yml"
    path.write_text(_workflow(f"- name: Latency\n  run: {LATENCY_STEP}\n"))
    assert chk.main([str(path)]) == 1
    out = capsys.readouterr().out
    assert "ci.yml:" in out
    assert "defaults: run: shell: bash -eo pipefail" in out


def test_main_exits_0_for_the_fixed_form(tmp_path, capsys):
    path = tmp_path / "ci.yml"
    path.write_text(_workflow(f"- name: Latency\n  run: {LATENCY_STEP}\n", workflow_shell="bash -eo pipefail {0}"))
    assert chk.main([str(path)]) == 0
    assert "0 pipeline line(s)" in capsys.readouterr().out


def test_main_exit_code_is_1_if_any_file_is_bad(tmp_path):
    good = tmp_path / "good.yml"
    bad = tmp_path / "bad.yml"
    good.write_text(_workflow("- name: g\n  run: make x\n"))
    bad.write_text(_workflow(f"- name: b\n  run: {LATENCY_STEP}\n"))
    assert chk.main([str(good), str(bad)]) == 1


def test_main_exits_2_for_invalid_yaml(tmp_path, capsys):
    path = tmp_path / "broken.yml"
    path.write_text("jobs: [unclosed\n")
    assert chk.main([str(path)]) == 2
    assert "cannot read" in capsys.readouterr().err


def test_main_exits_2_for_a_file_that_is_not_a_mapping(tmp_path):
    path = tmp_path / "list.yml"
    path.write_text("- a\n- b\n")
    assert chk.main([str(path)]) == 2


def test_main_exits_2_for_a_missing_file(tmp_path):
    assert chk.main([str(tmp_path / "absent.yml")]) == 2


def test_main_exits_2_when_the_root_has_no_workflows(tmp_path, capsys):
    assert chk.main(["--root", str(tmp_path)]) == 2
    assert "no workflow files" in capsys.readouterr().err


def test_main_scans_workflows_and_composite_actions_under_root(tmp_path):
    (tmp_path / ".github/workflows").mkdir(parents=True)
    (tmp_path / ".github/actions/a").mkdir(parents=True)
    (tmp_path / ".github/workflows/ci.yml").write_text(_workflow("- name: g\n  run: make x\n"))
    (tmp_path / ".github/actions/a/action.yml").write_text(
        "name: a\nruns:\n  using: composite\n  steps:\n    - shell: sh\n      run: a | b\n"
    )
    assert chk.main(["--root", str(tmp_path)]) == 1


def test_repository_workflows_pass_the_check(capsys):
    assert chk.main(["--root", str(ROOT)]) == 0, capsys.readouterr().out
