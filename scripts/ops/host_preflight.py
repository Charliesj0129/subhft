#!/usr/bin/env python3
"""Read-only host preflight: lost Docker container egress, and the nftables flush hazard.

Runs ON the production host. It needs no sudo, uses only the standard library, and is
streamed there rather than installed (``make host-preflight`` runs
``ssh theshow 'python3 -' < scripts/ops/host_preflight.py``). It never changes host state:
it opens and closes TCP connections, and runs ``docker ps``, ``docker exec <c> python3 -c ...`` and
``systemctl is-enabled`` / ``is-active``. It is not ``scripts/host_preflight.sh``, which is the older
disk/memory/.env baseline.

Why it exists (docs/incidents/2026-12-13-docker-egress-lost-nftables-flush.md)
------------------------------------------------------------------------------
A separate project's installer ran ``systemctl enable --now nftables.service`` on the host.
Ubuntu's /etc/nftables.conf starts with ``flush ruleset``, which wiped Docker's iptables-nft
NAT/FORWARD rules. Every container on subhft_default then timed out on outbound TCP while the
host itself was fine. Docker healthchecks stayed "healthy", and the alert path (Alertmanager ->
hft-bot -> Telegram) died with the egress, so the pages never arrived. Nothing in the
deployment flow looked at container egress; this does.

Checks
------
egress:<container>   for each running container, the same TCP connect is made from the host and
                     from inside the container (``docker exec <c> python3 -c ...``).
                     host OK + container FAIL => FAIL "container egress lost (docker NAT rules missing?)"
                     host cannot connect       => could not check (not attributable to Docker)
nftables-flush       docker.service active AND (nftables.service enabled or active) AND the
                     nftables config has an uncommented ``flush ruleset``  => FAIL.
                     Only the main config file is read: a ``flush ruleset`` inside an
                     ``include``d file is not seen.

Exit code: 0 all checks ok, 1 at least one FAIL, 2 nothing failed but at least one check could
not run (or bad arguments). A proven FAIL outranks a check that could not run. An unexpected
error inside a check is reported as "could not check", never as a bare traceback (which would
exit 1 and read as a FAIL).

Usage::

    python3 scripts/ops/host_preflight.py [--containers hft-engine,hft-bot] [--target 1.1.1.1:443]
                                          [--timeout 5] [--nftables-conf /etc/nftables.conf] [--json]
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, TextIO, Tuple

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_UNCHECKED = 2

STATUS_OK = "ok"
STATUS_FAIL = "fail"
STATUS_UNKNOWN = "unknown"

DEFAULT_CONTAINERS = ("hft-engine", "hft-bot")
DEFAULT_TARGET = "1.1.1.1:443"
DEFAULT_TIMEOUT_S = 5.0
DEFAULT_NFTABLES_CONF = "/etc/nftables.conf"

DOCKER_UNIT = "docker.service"
NFTABLES_UNIT = "nftables.service"

# Returncodes the runner invents when there is no real process exit status.
RC_TIMEOUT = 124
RC_NOT_RUNNABLE = 127

# docker exec starts a process inside the container and python3 has to boot before it connects.
EXEC_OVERHEAD_S = 15.0
DOCKER_PS_TIMEOUT_S = 15.0
SYSTEMCTL_TIMEOUT_S = 10.0

EGRESS_LOST_MESSAGE = "container egress lost (docker NAT rules missing?)"

# One probe, run verbatim on the host and inside each container, so both sides measure the same thing.
# It prints a marker line: a missing marker means the probe itself did not run (not "no egress").
PROBE_SOURCE = (
    "import socket, sys\n"
    "host, port, timeout = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])\n"
    "try:\n"
    "    socket.create_connection((host, port), timeout=timeout).close()\n"
    "except Exception as exc:\n"
    "    print('EGRESS_FAIL ' + type(exc).__name__ + ': ' + str(exc))\n"
    "    sys.exit(1)\n"
    "print('EGRESS_OK')\n"
)

_ENABLED_STATES = ("enabled", "enabled-runtime")
_ACTIVE_STATES = ("active", "reloading", "activating")
_FLUSH_RULESET = re.compile(r"^\s*flush\s+ruleset(\s|$)")

EGRESS_REMEDIATION = [
    "The host reaches the target but this container does not: Docker's NAT/FORWARD rules are probably gone.",
    "Read the nftables-flush result: if nftables.service is enabled or active it must be disabled first, "
    "or the rules are wiped again.",
    "Then restore Docker's rules by restarting the docker service in a controlled stop -> 60 s -> start window "
    "(docs/runbooks/deployment.md, D6a and D11). That needs sudo and an authorised window; this script never does it.",
    "While egress is lost, Telegram pages from Alertmanager -> hft-bot do not arrive: read Prometheus and "
    "Alertmanager directly instead of waiting for a page.",
]

NFTABLES_REMEDIATION = [
    "Disable nftables.service so nothing re-runs the flush: sudo systemctl disable nftables.service "
    "(do not add --now).",
    "Never stop nftables.service to 'undo' it: its ExecStop also runs flush ruleset and would wipe Docker's rules again.",
    "Rebuild Docker's rules by restarting the docker service in a controlled stop -> 60 s -> start window "
    "(docs/runbooks/deployment.md, D6a and D11); this needs sudo and an authorised window.",
    "Re-run make host-preflight: both checks must be ok before the deploy continues.",
]


@dataclass(frozen=True)
class RunResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


Runner = Callable[[Sequence[str], float], RunResult]
FileReader = Callable[[str], str]


def subprocess_runner(argv: Sequence[str], timeout_s: float) -> RunResult:
    """Run argv with no shell and no stdin; map a timeout / missing binary to a returncode."""
    try:
        proc = subprocess.run(
            list(argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return RunResult(RC_TIMEOUT, "", "timed out after %ss" % timeout_s)
    except OSError as exc:
        return RunResult(RC_NOT_RUNNABLE, "", str(exc))
    return RunResult(proc.returncode, proc.stdout, proc.stderr)


def read_text_file(path: str) -> str:
    with open(path, encoding="utf-8", errors="replace") as handle:
        return handle.read()


@dataclass
class Check:
    name: str
    status: str
    message: str
    detail: Dict[str, object] = field(default_factory=dict)
    remediation: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, object]:
        return {
            "name": self.name,
            "status": self.status,
            "message": self.message,
            "detail": self.detail,
            "remediation": self.remediation,
        }


@dataclass
class Report:
    target: str
    checks: List[Check]

    @property
    def status(self) -> str:
        statuses = {check.status for check in self.checks}
        if STATUS_FAIL in statuses:
            return STATUS_FAIL
        if STATUS_UNKNOWN in statuses or not statuses:
            return STATUS_UNKNOWN
        return STATUS_OK

    @property
    def exit_code(self) -> int:
        return {STATUS_OK: EXIT_OK, STATUS_FAIL: EXIT_FAIL, STATUS_UNKNOWN: EXIT_UNCHECKED}[self.status]

    def to_dict(self) -> Dict[str, object]:
        return {
            "status": self.status,
            "exit_code": self.exit_code,
            "target": self.target,
            "checks": [check.to_dict() for check in self.checks],
        }

    def render(self) -> str:
        labels = {STATUS_OK: "[ OK ]", STATUS_FAIL: "[FAIL]", STATUS_UNKNOWN: "[ ?? ]"}
        lines = ["host preflight: %s (exit %d), egress target %s" % (self.status.upper(), self.exit_code, self.target)]
        for check in self.checks:
            lines.append("%s %s: %s" % (labels[check.status], check.name, check.message))
            if check.status == STATUS_OK:
                continue
            for key, value in check.detail.items():
                lines.append("         %s: %s" % (key, value))
            for step in check.remediation:
                lines.append("         -> %s" % step)
        return "\n".join(lines) + "\n"


# --- (a) container egress ------------------------------------------------------------------------


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][:200] if lines else ""


def parse_probe(result: RunResult) -> Tuple[Optional[bool], str]:
    """(True, '') connected; (False, error) the probe ran and could not connect; (None, why) it did not run."""
    for line in result.stdout.splitlines():
        line = line.strip()
        if line == "EGRESS_OK":
            return True, ""
        if line.startswith("EGRESS_FAIL"):
            return False, line[len("EGRESS_FAIL") :].strip()
    why = _last_line(result.stderr) or _last_line(result.stdout) or "no output"
    return None, "rc=%d: %s" % (result.returncode, why)


def _probe_args(host: str, port: int, timeout_s: float) -> List[str]:
    return [PROBE_SOURCE, host, str(port), str(float(timeout_s))]


def check_egress(run: Runner, containers: Sequence[str], host: str, port: int, timeout_s: float) -> List[Check]:
    target = "%s:%d" % (host, port)
    budget_s = timeout_s + EXEC_OVERHEAD_S

    def unknown_all(message: str, **detail: object) -> List[Check]:
        return [Check("egress:%s" % name, STATUS_UNKNOWN, message, dict(detail)) for name in containers]

    host_argv = [sys.executable or "python3", "-c"] + _probe_args(host, port, timeout_s)
    host_ok, host_detail = parse_probe(run(host_argv, budget_s))
    if host_ok is None:
        return unknown_all("could not run the connect probe on the host", host_probe=host_detail)
    if host_ok is False:
        return unknown_all(
            "the host cannot connect to %s either (upstream outage or wrong --target): "
            "a container failure would not be attributable to Docker" % target,
            host_connect=host_detail,
        )

    listing = run(["docker", "ps", "--format", "{{.Names}}"], DOCKER_PS_TIMEOUT_S)
    if listing.returncode != 0:
        return unknown_all(
            "could not list running containers (docker unreachable?)",
            docker_ps=_last_line(listing.stderr) or "rc=%d" % listing.returncode,
        )
    running = set(listing.stdout.split())

    checks: List[Check] = []
    for name in containers:
        label = "egress:%s" % name
        if name not in running:
            checks.append(Check(label, STATUS_UNKNOWN, "container is not running: its egress was not checked"))
            continue
        exec_argv = ["docker", "exec", name, "python3", "-c"] + _probe_args(host, port, timeout_s)
        connected, container_detail = parse_probe(run(exec_argv, budget_s))
        if connected is True:
            checks.append(Check(label, STATUS_OK, "container connected to %s like the host" % target))
        elif connected is False:
            detail = {"target": target, "host_connect": "ok", "container_connect": container_detail}
            checks.append(Check(label, STATUS_FAIL, EGRESS_LOST_MESSAGE, detail, list(EGRESS_REMEDIATION)))
        else:
            message = "could not run the connect probe inside the container (python3 missing, or docker exec hung)"
            checks.append(Check(label, STATUS_UNKNOWN, message, {"docker_exec": container_detail}))
    return checks


# --- (b) nftables flush hazard ---------------------------------------------------------------------


def has_uncommented_flush_ruleset(text: str) -> bool:
    for line in text.splitlines():
        code = line.split("#", 1)[0]
        for statement in code.split(";"):
            if _FLUSH_RULESET.match(statement):
                return True
    return False


def _unit_state(run: Runner, verb: str, unit: str) -> Optional[str]:
    """The state word systemctl prints, 'not-found' for a missing unit, None if systemctl gave no answer."""
    result = run(["systemctl", verb, unit], SYSTEMCTL_TIMEOUT_S)
    if result.returncode in (RC_TIMEOUT, RC_NOT_RUNNABLE):
        return None
    words = result.stdout.strip().splitlines()
    if words:
        return words[0].strip().lower()
    error = result.stderr.lower()
    if "failed to connect" in error:
        return None
    if "no such file" in error or "not-found" in error or "could not be found" in error:
        return "not-found"
    return None


def check_nftables(run: Runner, read_text: FileReader, conf_path: str) -> Check:
    name = "nftables-flush"
    docker = _unit_state(run, "is-active", DOCKER_UNIT)
    enabled = _unit_state(run, "is-enabled", NFTABLES_UNIT)
    active = _unit_state(run, "is-active", NFTABLES_UNIT)
    states = {DOCKER_UNIT: docker, "%s enabled" % NFTABLES_UNIT: enabled, "%s active" % NFTABLES_UNIT: active}
    if docker is None or enabled is None or active is None:
        return Check(name, STATUS_UNKNOWN, "could not read systemd state (systemctl unavailable or timed out)", states)
    if docker not in _ACTIVE_STATES:
        return Check(name, STATUS_OK, "%s is %s: no Docker rules for nftables to flush" % (DOCKER_UNIT, docker), states)
    if enabled not in _ENABLED_STATES and active not in _ACTIVE_STATES:
        message = "%s is %s/%s: it cannot flush Docker's rules" % (NFTABLES_UNIT, enabled, active)
        return Check(name, STATUS_OK, message, states)
    try:
        conf = read_text(conf_path)
    except FileNotFoundError:
        return Check(name, STATUS_OK, "%s does not exist: nothing for %s to load" % (conf_path, NFTABLES_UNIT), states)
    except OSError as exc:
        return Check(name, STATUS_UNKNOWN, "could not read %s: %s" % (conf_path, exc), states)
    if has_uncommented_flush_ruleset(conf):
        message = (
            "%s (enabled=%s, active=%s) can flush Docker's rules: %s has an uncommented 'flush ruleset' and %s is active"
            % (NFTABLES_UNIT, enabled, active, conf_path, DOCKER_UNIT)
        )
        return Check(name, STATUS_FAIL, message, states, list(NFTABLES_REMEDIATION))
    return Check(name, STATUS_OK, "%s has no uncommented 'flush ruleset'" % conf_path, states)


# --- driver ----------------------------------------------------------------------------------------


def _isolated(names: Sequence[str], func: Callable[[], List[Check]]) -> List[Check]:
    """Run one check; an unexpected error becomes 'could not check' for the names it owned."""
    try:
        return func()
    except Exception as exc:  # fail closed: a crashed check must not read as a pass, nor as a FAIL
        message = "check crashed: %s: %s" % (type(exc).__name__, exc)
        return [Check(name, STATUS_UNKNOWN, message) for name in names]


def run_preflight(
    run: Runner,
    read_text: FileReader,
    containers: Sequence[str],
    host: str,
    port: int,
    timeout_s: float,
    nftables_conf: str,
) -> Report:
    egress = _isolated(
        ["egress:%s" % name for name in containers],
        lambda: check_egress(run, containers, host, port, timeout_s),
    )
    nftables = _isolated(["nftables-flush"], lambda: [check_nftables(run, read_text, nftables_conf)])
    return Report("%s:%d" % (host, port), egress + nftables)


def parse_target(value: str) -> Tuple[str, int]:
    host, sep, port_text = value.rpartition(":")
    if not sep or not host or not port_text.isdigit() or not 0 < int(port_text) <= 65535:
        raise ValueError("--target must be HOST:PORT with a port of 1-65535, got %r" % value)
    return host, int(port_text)


def parse_containers(value: str) -> List[str]:
    names = [name.strip() for name in value.split(",") if name.strip()]
    if not names:
        raise ValueError("--containers needs at least one container name")
    return names


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="host_preflight.py",
        description="Read-only host preflight: container egress and the nftables flush hazard. "
        "Exit 0 ok, 1 fail, 2 could not check.",
    )
    parser.add_argument("--containers", default=",".join(DEFAULT_CONTAINERS), help="comma-separated container names")
    parser.add_argument("--target", default=DEFAULT_TARGET, help="HOST:PORT to connect to (default %(default)s)")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S, help="connect timeout in seconds")
    parser.add_argument("--nftables-conf", default=DEFAULT_NFTABLES_CONF, help="nftables config to inspect")
    parser.add_argument("--json", action="store_true", help="print one JSON document instead of text")
    return parser


def main(
    argv: Optional[Sequence[str]] = None,
    runner: Optional[Runner] = None,
    read_text: Optional[FileReader] = None,
    out: Optional[TextIO] = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        host, port = parse_target(args.target)
        containers = parse_containers(args.containers)
    except ValueError as exc:
        parser.error(str(exc))
    if not args.timeout > 0:
        parser.error("--timeout must be greater than 0")
    report = run_preflight(
        runner or subprocess_runner,
        read_text or read_text_file,
        containers,
        host,
        port,
        args.timeout,
        args.nftables_conf,
    )
    stream = out or sys.stdout
    if args.json:
        stream.write(json.dumps(report.to_dict(), indent=2, sort_keys=True) + "\n")
    else:
        stream.write(report.render())
    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
