"""Host preflight: lost Docker container egress and the nftables flush hazard.

Regression class: on 2026-12-13 a separate project's installer ran
"systemctl enable --now nftables.service" on the production host. Ubuntu's
/etc/nftables.conf starts with "flush ruleset", which wiped Docker's iptables-nft
NAT/FORWARD rules, so every container lost outbound TCP while the host stayed fine.
Healthchecks stayed green and the alert path (Alertmanager -> hft-bot -> Telegram)
died with the egress, so nobody was told for about 32 hours.

scripts/ops/host_preflight.py runs ON the host and must turn that state into a
non-zero exit. Every command it issues goes through an injected runner, so these
tests replay the incident (and each variant of it) without a host, a Docker daemon
or a network. Two cases run the real probe code against a loopback socket so the
EGRESS_OK / EGRESS_FAIL marker protocol is exercised end to end.
"""

from __future__ import annotations

import importlib.util
import io
import json
import re
import socket
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = REPO_ROOT / "scripts" / "ops" / "host_preflight.py"
MAKEFILE = REPO_ROOT / "Makefile"
RUNBOOK = REPO_ROOT / "docs" / "runbooks" / "deployment.md"
INCIDENT_DOC = REPO_ROOT / "docs" / "incidents" / "2026-12-13-docker-egress-lost-nftables-flush.md"
INCIDENT_INDEX = REPO_ROOT / "docs" / "incidents" / "README.md"

EGRESS_LOST = "container egress lost (docker NAT rules missing?)"

# The stock Ubuntu file: it opens with "flush ruleset".
UBUNTU_NFTABLES_CONF = (
    "#!/usr/sbin/nft -f\n"
    "\n"
    "flush ruleset\n"
    "\n"
    "table inet filter {\n"
    "\tchain input {\n"
    "\t\ttype filter hook input priority 0;\n"
    "\t}\n"
    "}\n"
)
NFTABLES_CONF_WITHOUT_FLUSH = (
    "#!/usr/sbin/nft -f\n\ntable inet filter {\n\tchain input {\n\t\ttype filter hook input priority 0;\n\t}\n}\n"
)


@pytest.fixture(scope="module")
def mod():
    name = "host_preflight_under_test"
    spec = importlib.util.spec_from_file_location(name, SCRIPT_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses resolves string annotations through sys.modules
    spec.loader.exec_module(module)
    return module


class FakeHost:
    """Answers every command the preflight issues and records each call.

    host_connect / container_connect values: "ok", "fail" (connect refused or timed out),
    "no-python" (docker exec cannot start python3) or "timeout" (the command itself hung).
    nft_* / docker_active values are systemd states; None means systemctl is not runnable.
    """

    def __init__(
        self,
        mod,
        *,
        host_connect="ok",
        container_connect=None,
        running=("hft-engine", "hft-bot"),
        docker_ps_rc=0,
        docker_active="active",
        nft_enabled="disabled",
        nft_active="inactive",
    ):
        self.mod = mod
        self.host_connect = host_connect
        self.container_connect = container_connect or {}
        self.running = tuple(running)
        self.docker_ps_rc = docker_ps_rc
        self.docker_active = docker_active
        self.nft_enabled = nft_enabled
        self.nft_active = nft_active
        self.calls = []

    def __call__(self, argv, timeout_s):
        argv = tuple(argv)
        self.calls.append((argv, timeout_s))
        if argv[0] == "docker" and argv[1] == "ps":
            if self.docker_ps_rc:
                return self.mod.RunResult(self.docker_ps_rc, "", "Cannot connect to the Docker daemon")
            return self.mod.RunResult(0, "\n".join(self.running) + "\n", "")
        if argv[0] == "docker" and argv[1] == "exec":
            return self._probe(self.container_connect.get(argv[2], "ok"))
        if argv[0] == "systemctl":
            return self._systemctl(argv[1], argv[2])
        if "-c" in argv:
            return self._probe(self.host_connect)
        raise AssertionError(f"unexpected command {argv!r}")

    def _probe(self, kind):
        results = {
            "ok": (0, "EGRESS_OK\n", ""),
            "fail": (1, "EGRESS_FAIL TimeoutError: timed out\n", ""),
            "no-python": (127, "", 'OCI runtime exec failed: exec: "python3": executable file not found in $PATH'),
            "timeout": (124, "", "timed out after 20.0s"),
        }
        rc, out, err = results[kind]
        return self.mod.RunResult(rc, out, err)

    def _systemctl(self, verb, unit):
        if unit == "docker.service":
            state = self.docker_active
        elif unit == "nftables.service":
            state = self.nft_enabled if verb == "is-enabled" else self.nft_active
        else:
            raise AssertionError(f"unexpected unit {unit!r}")
        if state is None:
            return self.mod.RunResult(127, "", "systemctl: command not found")
        if state == "not-found":
            err = f"Failed to get unit file state for {unit}: No such file or directory"
            return self.mod.RunResult(1, "", err)
        rc = 0 if state in ("enabled", "active") else (1 if verb == "is-enabled" else 3)
        return self.mod.RunResult(rc, state + "\n", "")

    def commands(self):
        return [argv for argv, _ in self.calls]


class Reader:
    """Stands in for reading /etc/nftables.conf."""

    def __init__(self, text=None, exc=None):
        self.text = text
        self.exc = exc
        self.paths = []

    def __call__(self, path):
        self.paths.append(path)
        if self.exc is not None:
            raise self.exc
        return self.text


def run_json(mod, host, reader=None, *argv):
    out = io.StringIO()
    code = mod.main(["--json", *argv], runner=host, read_text=reader or Reader(UBUNTU_NFTABLES_CONF), out=out)
    data = json.loads(out.getvalue())
    return code, data, {c["name"]: c for c in data["checks"]}


# --- all clear ---------------------------------------------------------------------------------


def test_all_clear_exits_zero(mod):
    code, data, checks = run_json(mod, FakeHost(mod))

    assert code == 0
    assert data["status"] == "ok"
    assert data["exit_code"] == 0
    assert set(checks) == {"egress:hft-engine", "egress:hft-bot", "nftables-flush"}
    assert {c["status"] for c in checks.values()} == {"ok"}


def test_exit_codes_are_ok_fail_could_not_check(mod):
    assert (mod.EXIT_OK, mod.EXIT_FAIL, mod.EXIT_UNCHECKED) == (0, 1, 2)


# --- (a) container egress ----------------------------------------------------------------------


def test_container_without_egress_while_host_is_fine_fails(mod):
    host = FakeHost(mod, container_connect={"hft-engine": "fail"})

    code, data, checks = run_json(mod, host)

    assert code == 1
    assert data["status"] == "fail"
    engine = checks["egress:hft-engine"]
    assert engine["status"] == "fail"
    assert engine["message"] == EGRESS_LOST
    assert engine["detail"]["host_connect"] == "ok"
    assert "timed out" in engine["detail"]["container_connect"]
    assert checks["egress:hft-bot"]["status"] == "ok"


def test_incident_replay_every_container_dark_and_nftables_armed_fails_all_three_checks(mod):
    host = FakeHost(
        mod,
        container_connect={"hft-engine": "fail", "hft-bot": "fail"},
        nft_enabled="enabled",
        nft_active="active",
    )

    code, _, checks = run_json(mod, host, Reader(UBUNTU_NFTABLES_CONF))

    assert code == 1
    assert {n: c["status"] for n, c in checks.items()} == {
        "egress:hft-engine": "fail",
        "egress:hft-bot": "fail",
        "nftables-flush": "fail",
    }


@pytest.mark.parametrize("host_connect", ["fail", "timeout", "no-python"])
def test_host_that_cannot_reach_the_target_is_could_not_check_not_a_container_fault(mod, host_connect):
    host = FakeHost(mod, host_connect=host_connect, container_connect={"hft-engine": "fail", "hft-bot": "fail"})

    code, _, checks = run_json(mod, host)

    assert code == 2
    assert checks["egress:hft-engine"]["status"] == "unknown"
    assert checks["egress:hft-bot"]["status"] == "unknown"
    assert not [argv for argv in host.commands() if argv[:2] == ("docker", "exec")]


def test_listed_container_that_is_not_running_is_could_not_check(mod):
    host = FakeHost(mod, running=("hft-engine",))

    code, _, checks = run_json(mod, host)

    assert code == 2
    assert checks["egress:hft-engine"]["status"] == "ok"
    assert checks["egress:hft-bot"]["status"] == "unknown"
    assert "not running" in checks["egress:hft-bot"]["message"]
    assert not [argv for argv in host.commands() if argv[:3] == ("docker", "exec", "hft-bot")]


@pytest.mark.parametrize("kind", ["no-python", "timeout"])
def test_probe_that_cannot_run_inside_the_container_is_could_not_check(mod, kind):
    host = FakeHost(mod, container_connect={"hft-engine": kind})

    code, _, checks = run_json(mod, host)

    assert code == 2
    assert checks["egress:hft-engine"]["status"] == "unknown"
    assert "could not run" in checks["egress:hft-engine"]["message"]


def test_unreachable_docker_daemon_is_could_not_check_for_every_container(mod):
    code, _, checks = run_json(mod, FakeHost(mod, docker_ps_rc=1))

    assert code == 2
    assert checks["egress:hft-engine"]["status"] == "unknown"
    assert checks["egress:hft-bot"]["status"] == "unknown"
    assert checks["nftables-flush"]["status"] == "ok"


def test_a_proven_fail_outranks_a_check_that_could_not_run(mod):
    host = FakeHost(mod, running=("hft-engine",), container_connect={"hft-engine": "fail"})

    code, data, checks = run_json(mod, host)

    assert checks["egress:hft-bot"]["status"] == "unknown"
    assert code == 1
    assert data["status"] == "fail"


def test_containers_target_and_timeout_are_configurable(mod):
    host = FakeHost(mod, running=("alpha", "beta"))

    code, data, checks = run_json(
        mod, host, None, "--containers", "alpha, beta,", "--target", "9.9.9.9:53", "--timeout", "2"
    )

    assert code == 0
    assert data["target"] == "9.9.9.9:53"
    assert set(checks) == {"egress:alpha", "egress:beta", "nftables-flush"}
    probes = [(argv, t) for argv, t in host.calls if "-c" in argv]
    assert len(probes) == 3  # host + two containers, same probe code on each side
    for argv, budget in probes:
        assert argv[-3:] == ("9.9.9.9", "53", "2.0")
        assert budget > 2.0  # the runner waits longer than the connect timeout it asked for
    assert [argv[2] for argv in host.commands() if argv[:2] == ("docker", "exec")] == ["alpha", "beta"]


# --- (b) nftables flush hazard -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("enabled", "active"),
    [("enabled", "inactive"), ("disabled", "active"), ("enabled", "active"), ("enabled-runtime", "inactive")],
)
def test_flush_ruleset_with_nftables_enabled_or_active_while_docker_runs_fails(mod, enabled, active):
    host = FakeHost(mod, nft_enabled=enabled, nft_active=active)
    reader = Reader(UBUNTU_NFTABLES_CONF)

    code, _, checks = run_json(mod, host, reader)

    check = checks["nftables-flush"]
    assert code == 1
    assert check["status"] == "fail"
    assert "flush ruleset" in check["message"]
    assert reader.paths == ["/etc/nftables.conf"]


def test_nftables_failure_carries_the_remediation(mod):
    host = FakeHost(mod, nft_enabled="enabled", nft_active="active")

    _, _, checks = run_json(mod, host)

    text = " ".join(checks["nftables-flush"]["remediation"]).lower()
    assert "disable nftables.service" in text
    assert "never stop nftables.service" in text
    assert "execstop" in text
    assert "stop -> 60 s -> start" in text
    assert "docker" in text


def test_nftables_conf_path_is_configurable(mod):
    host = FakeHost(mod, nft_enabled="enabled")
    reader = Reader(UBUNTU_NFTABLES_CONF)

    run_json(mod, host, reader, "--nftables-conf", "/srv/nft/rules.nft")

    assert reader.paths == ["/srv/nft/rules.nft"]


def test_commented_out_flush_ruleset_is_not_flagged(mod):
    conf = "#!/usr/sbin/nft -f\n# flush ruleset\n   #flush ruleset\ntable inet filter {\n}\n"
    host = FakeHost(mod, nft_enabled="enabled", nft_active="active")

    code, _, checks = run_json(mod, host, Reader(conf))

    assert code == 0
    assert checks["nftables-flush"]["status"] == "ok"


def test_enabled_nftables_without_flush_ruleset_is_ok(mod):
    host = FakeHost(mod, nft_enabled="enabled", nft_active="active")

    code, _, checks = run_json(mod, host, Reader(NFTABLES_CONF_WITHOUT_FLUSH))

    assert code == 0
    assert checks["nftables-flush"]["status"] == "ok"


@pytest.mark.parametrize("enabled", ["disabled", "masked", "static", "not-found"])
def test_nftables_neither_enabled_nor_active_is_ok_even_with_flush_in_the_conf(mod, enabled):
    host = FakeHost(mod, nft_enabled=enabled, nft_active="inactive")
    reader = Reader(UBUNTU_NFTABLES_CONF)

    code, _, checks = run_json(mod, host, reader)

    assert code == 0
    assert checks["nftables-flush"]["status"] == "ok"
    assert reader.paths == []


@pytest.mark.parametrize("docker_state", ["inactive", "failed", "not-found"])
def test_flush_hazard_does_not_apply_while_docker_is_not_active(mod, docker_state):
    host = FakeHost(mod, docker_active=docker_state, nft_enabled="enabled", nft_active="active")

    _, _, checks = run_json(mod, host, Reader(UBUNTU_NFTABLES_CONF))

    assert checks["nftables-flush"]["status"] == "ok"
    assert (
        "not apply" in checks["nftables-flush"]["message"] or "no Docker rules" in checks["nftables-flush"]["message"]
    )


@pytest.mark.parametrize("which", ["docker_active", "nft_enabled", "nft_active"])
def test_unreadable_systemd_state_is_could_not_check(mod, which):
    host = FakeHost(mod, **{which: None})

    code, _, checks = run_json(mod, host)

    assert code == 2
    assert checks["nftables-flush"]["status"] == "unknown"


def test_unreadable_nftables_conf_is_could_not_check(mod):
    host = FakeHost(mod, nft_enabled="enabled", nft_active="active")

    code, _, checks = run_json(mod, host, Reader(exc=PermissionError(13, "Permission denied")))

    assert code == 2
    assert checks["nftables-flush"]["status"] == "unknown"
    assert "Permission denied" in checks["nftables-flush"]["message"]


def test_missing_nftables_conf_means_there_is_nothing_to_flush(mod):
    host = FakeHost(mod, nft_enabled="enabled", nft_active="active")

    code, _, checks = run_json(mod, host, Reader(exc=FileNotFoundError(2, "No such file")))

    assert code == 0
    assert checks["nftables-flush"]["status"] == "ok"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("flush ruleset\n", True),
        ("flush ruleset inet\n", True),
        ("   flush ruleset\n", True),
        ("\tflush\truleset\n", True),
        ("flush ruleset # wipe everything\n", True),
        ("table inet t {}; flush ruleset\n", True),
        ("#flush ruleset\n", False),
        ("  # flush ruleset\n", False),
        ("flush table inet filter\n", False),
        ("flush rulesets\n", False),
        ("add rule inet filter input accept # flush ruleset\n", False),
        ("# disabled on purpose; flush ruleset\n", False),
        ("table inet t {} # kept; flush ruleset\n", False),
        ("", False),
    ],
)
def test_flush_ruleset_detection(mod, text, expected):
    assert mod.has_uncommented_flush_ruleset(text) is expected


# --- crash safety, output, arguments -----------------------------------------------------------


def test_a_crashing_check_is_could_not_check_never_a_bare_traceback_exit_one(mod):
    def runner(argv, timeout_s):
        raise RuntimeError("boom")

    out = io.StringIO()
    code = mod.main(["--json"], runner=runner, read_text=Reader(UBUNTU_NFTABLES_CONF), out=out)

    data = json.loads(out.getvalue())
    assert code == 2
    assert {c["status"] for c in data["checks"]} == {"unknown"}
    assert all("boom" in c["message"] for c in data["checks"])


def test_json_output_is_one_document_that_agrees_with_the_exit_code(mod):
    host = FakeHost(mod, container_connect={"hft-bot": "fail"})
    out = io.StringIO()

    code = mod.main(["--json"], runner=host, read_text=Reader(NFTABLES_CONF_WITHOUT_FLUSH), out=out)

    data = json.loads(out.getvalue())
    assert code == data["exit_code"] == 1
    assert data["status"] == "fail"
    for check in data["checks"]:
        assert set(check) >= {"name", "status", "message", "detail", "remediation"}


def test_human_output_names_each_check_its_status_and_the_remediation(mod):
    host = FakeHost(mod, container_connect={"hft-engine": "fail"}, nft_enabled="enabled")
    out = io.StringIO()

    code = mod.main([], runner=host, read_text=Reader(UBUNTU_NFTABLES_CONF), out=out)

    text = out.getvalue()
    assert code == 1
    assert "[FAIL] egress:hft-engine" in text
    assert EGRESS_LOST in text
    assert "[ OK ] egress:hft-bot" in text
    assert "[FAIL] nftables-flush" in text
    assert "disable nftables.service" in text
    assert "exit 1" in text


@pytest.mark.parametrize(
    "argv",
    [
        ["--target", "nonsense"],
        ["--target", "1.1.1.1:0"],
        ["--target", "1.1.1.1:99999"],
        ["--target", ":443"],
        ["--timeout", "0"],
        ["--timeout", "-3"],
        ["--containers", " , "],
        ["--no-such-flag"],
    ],
)
def test_bad_arguments_exit_two_not_one(mod, argv):
    with pytest.raises(SystemExit) as exc:
        mod.main(argv, runner=FakeHost(mod), read_text=Reader(UBUNTU_NFTABLES_CONF), out=io.StringIO())

    assert exc.value.code == 2


def test_preflight_only_issues_read_only_commands_and_never_sudo(mod):
    host = FakeHost(
        mod,
        container_connect={"hft-engine": "fail", "hft-bot": "fail"},
        nft_enabled="enabled",
        nft_active="active",
    )

    run_json(mod, host)

    assert host.commands()
    for argv in host.commands():
        assert "sudo" not in argv
        if argv[0] == "docker":
            assert argv[1] in ("ps", "exec")
            if argv[1] == "exec":
                assert argv[3:6] == ("python3", "-c", mod.PROBE_SOURCE)
        elif argv[0] == "systemctl":
            assert argv[1] in ("is-enabled", "is-active")
        else:
            assert argv[1:3] == ("-c", mod.PROBE_SOURCE)


# --- the real runner and the real probe ---------------------------------------------------------


def test_subprocess_runner_reports_exit_code_stdout_timeout_and_missing_binary(mod):
    done = mod.subprocess_runner([sys.executable, "-c", "import sys; print('hi'); sys.exit(3)"], 20)
    hung = mod.subprocess_runner([sys.executable, "-c", "import time; time.sleep(30)"], 0.3)
    missing = mod.subprocess_runner(["/nonexistent/binary-for-host-preflight"], 5)

    assert (done.returncode, done.stdout.strip()) == (3, "hi")
    assert hung.returncode == mod.RC_TIMEOUT
    assert missing.returncode == mod.RC_NOT_RUNNABLE


def test_real_probe_reports_ok_against_a_listening_socket_and_fail_against_a_closed_port(mod):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        open_port = listener.getsockname()[1]
        ok = mod.subprocess_runner([sys.executable, "-c", mod.PROBE_SOURCE, "127.0.0.1", str(open_port), "2.0"], 20)
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        closed_port = closed.getsockname()[1]
    refused = mod.subprocess_runner([sys.executable, "-c", mod.PROBE_SOURCE, "127.0.0.1", str(closed_port), "2.0"], 20)

    assert mod.parse_probe(ok) == (True, "")
    connected, detail = mod.parse_probe(refused)
    assert connected is False
    assert detail


def test_script_is_stdlib_only_so_it_can_be_streamed_to_the_host(mod):
    imported = set(re.findall(r"^(?:import|from)\s+([A-Za-z_][\w]*)", SCRIPT_PATH.read_text(), re.MULTILINE))

    assert imported
    assert imported <= set(sys.stdlib_module_names)


# --- wiring: make target, deploy runbook, incident record --------------------------------------


def _section(text, heading):
    """Body of the "## " section whose heading line starts with `heading`, up to the next "## " heading."""
    start = text.index(heading)
    nxt = re.search(r"^## ", text[start + len(heading) :], re.MULTILINE)
    return text[start : start + len(heading) + nxt.start()] if nxt else text[start:]


def test_make_target_streams_the_script_to_the_host_over_a_literal_ssh_alias():
    makefile = MAKEFILE.read_text()
    recipe = re.search(r"^host-preflight:[^\n]*\n((?:\t[^\n]*\n?)+)", makefile, re.MULTILINE)

    assert recipe is not None, "make host-preflight does not exist"
    assert "ssh theshow 'python3 -' < scripts/ops/host_preflight.py" in recipe.group(1)
    phony = next(line for line in makefile.splitlines() if line.startswith(".PHONY:") and " help " in line)
    assert " host-preflight " in phony + " "


def test_deploy_runbook_requires_the_preflight_before_and_after_the_restart():
    text = RUNBOOK.read_text()

    checklist = _section(text, "## Pre-deploy checklist")
    class_a = _section(text, "## Procedure — Class A")
    baseline = _section(text, "### D9 —")
    assert "make host-preflight" in checklist
    assert "make host-preflight" in baseline
    stop = class_a.index("docker compose stop hft-engine")
    start = class_a.index("docker compose start hft-engine")
    assert class_a.index("make host-preflight") < stop, "no preflight before the engine stop"
    assert class_a.rindex("make host-preflight") > start, "no preflight after the engine start"


def test_incident_is_recorded_in_the_incident_index():
    doc = INCIDENT_DOC.read_text()
    index = INCIDENT_INDEX.read_text()

    assert INCIDENT_DOC.name in index
    for needle in ("2026-12-13", "nftables.service", "flush ruleset", "hft-bot", "make host-preflight"):
        assert needle in doc
