"""Read-only comparison of the production host with a git commit.

Three ssh calls collect file hashes and modification times (src, config, scripts, compose files), the container
runtime settings (image id, restart policy, stop timeout; never the environment) and the deploy ledger. Nothing is
written on the host. The commit side comes from git objects, hashed with plain sha1 of the blob content so that it
matches sha1sum on the host (a git blob id is a different hash). Every difference becomes a finding that is either
approved by the manifest or uncontrolled; a file changed on the host with no ledger row is an unauthorised
deployment. A state that cannot be read is an error, and errors never produce a pass.
"""

from __future__ import annotations

import datetime as dt
import fnmatch
import hashlib
import math
import re
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import deploy_drift_ledger as ledger_mod
import deploy_drift_manifest as manifest_mod
import yaml

SCHEMA = "deploy-host-drift/1"
EXIT_PASS = 0
EXIT_DRIFT = 1
EXIT_UNKNOWN = 2

DEFAULT_SSH_HOST = "theshow"
DEFAULT_REMOTE_ROOT = "/home/charl/subhft"
DEFAULT_COMPOSE_FILE = "docker-compose.yml"
DEFAULT_LEDGER_WINDOW_MINUTES = 60
DEFAULT_SSH_TIMEOUT_S = 90
SCOPE_DIRS = ("src", "config", "scripts")
COMPOSE_GLOB = "docker-compose*.yml"
DOCKER_DEFAULT_STOP_TIMEOUT_S = 10
MAX_CLOCK_SKEW_S = 300
FILE_MODES = frozenset({"100644", "100755"})
SAMPLE_LIMIT = 5

FILES_SECTIONS = ("SHA1", "COMPOSE_SHA1", "STAT", "SPECIAL", "END")
DOCKER_FIELD_COUNT = 12
DOCKER_FORMAT = (
    "{{.Name}}|{{.Image}}|{{.Config.Image}}|{{.HostConfig.RestartPolicy.Name}}|"
    "{{.HostConfig.RestartPolicy.MaximumRetryCount}}|{{.Config.StopTimeout}}|{{.State.Status}}|{{.Created}}|"
    r"{{.State.StartedAt}}|{{.RestartCount}}|{{index .Config.Labels \"com.docker.compose.service\"}}|"
    r"{{index .Config.Labels \"com.docker.compose.project.config_files\"}}"
)
IMAGE_FORMAT = r"{{.Id}}|{{join .RepoTags \",\"}}"
LEDGER_COMMAND = "cat ~/deploy_ledger.tsv"

SHA1_LINE = re.compile(r"([0-9a-f]{40})  (.+)")
STAT_LINE = re.compile(r"(\d+) (\d+) (.+)")
SPECIAL_LINE = re.compile(r"(\S) (.+)")
DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ns|us|ms|s|m|h)")
IMAGE_DEFAULT = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*:?-([^}]*)\}")
IMAGE_VARIABLE = re.compile(r"\$")
DURATION_SECONDS = {"ns": 1e-9, "us": 1e-6, "ms": 1e-3, "s": 1.0, "m": 60.0, "h": 3600.0}


class CollectionError(RuntimeError):
    """A piece of state could not be read, so the check cannot vouch for it."""


@dataclass(frozen=True)
class RemoteOutput:
    code: int
    out: str
    err: str


SshRunner = Callable[[Sequence[str], int], RemoteOutput]


def run_ssh(argv: Sequence[str], timeout_s: int) -> RemoteOutput:
    try:
        proc = subprocess.run(
            list(argv),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError) as exc:
        raise CollectionError(f"{argv[0]} failed: {type(exc).__name__}: {exc}") from exc
    return RemoteOutput(proc.returncode, proc.stdout, proc.stderr)


def _quote_root(remote_root: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_./-]+", remote_root):
        raise CollectionError(f"remote root {remote_root!r} has characters outside [A-Za-z0-9_./-]")
    return remote_root


def files_command(remote_root: str) -> str:
    """Hashes, modification times and non-regular entries of the compared files; LC_ALL=C pins the output format."""
    scoped = 'find src config scripts -type f ! -path "*/__pycache__/*" ! -name "*.pyc"'
    compose = f'find . -maxdepth 1 -type f -name "{COMPOSE_GLOB}"'
    special = r'find src config scripts ! -type f ! -type d ! -path "*/__pycache__/*" -printf "%y %p\n"'
    steps = [
        f"cd {_quote_root(remote_root)}",
        "export LC_ALL=C",
        "date +%s",
        'echo "##SHA1"',
        f"{scoped} -print0 | xargs -0 -r sha1sum",
        'echo "##COMPOSE_SHA1"',
        f"{compose} -print0 | xargs -0 -r sha1sum",
        'echo "##STAT"',
        f'{scoped} -print0 | xargs -0 -r stat -c "%Y %s %n"',
        f'{compose} -print0 | xargs -0 -r stat -c "%Y %s %n"',
        'echo "##SPECIAL"',
        special,
        'echo "##END"',
    ]
    return " && ".join(steps)


def docker_command() -> str:
    """Per-container settings through an explicit --format, so no environment value can be printed."""
    inspect = f'docker inspect --format "{DOCKER_FORMAT}" $(docker ps -aq)'
    refs = 'docker inspect --format "{{.Config.Image}}" $(docker ps -aq) | sort -u'
    images = f'docker image inspect --format "{IMAGE_FORMAT}" $({refs})'
    return f'export LC_ALL=C && {inspect} && echo "##IMAGES" && {images}'


def ssh_argv(ssh_host: str, ssh_options: Sequence[str], command: str) -> list[str]:
    return ["ssh", *ssh_options, ssh_host, command]


def collect_capture(
    ssh_host: str,
    ssh_options: Sequence[str],
    remote_root: str,
    runner: SshRunner,
    timeout_s: int,
    clock: Callable[[], float],
) -> dict[str, Any]:
    capture: dict[str, Any] = {}
    stages = (("files", files_command(remote_root)), ("docker", docker_command()), ("ledger", LEDGER_COMMAND))
    for name, command in stages:
        result = runner(ssh_argv(ssh_host, ssh_options, command), timeout_s)
        if result.code != 0:
            tail = result.err.strip().splitlines()[-1:] or ["no error text"]
            raise CollectionError(f"{name}: ssh command exited {result.code}: {tail[0]}")
        capture[name] = result.out
        if name == "files":
            capture["collected_at_epoch"] = clock()
    return capture


@dataclass(frozen=True)
class HostFiles:
    host_epoch: int
    sha1: dict[str, str]
    mtime: dict[str, int]
    special: dict[str, str]


def _clean_path(path: str) -> str:
    return path[2:] if path.startswith("./") else path


def _split_sections(text: str) -> tuple[int, dict[str, list[str]]]:
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines or not lines[0].strip().isdecimal():
        raise CollectionError("files capture does not start with the host epoch")
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in lines[1:]:
        if line.startswith("##"):
            current = line[2:].strip()
            sections.setdefault(current, [])
        elif current is None:
            raise CollectionError("files capture has data before the first section marker")
        else:
            sections[current].append(line)
    missing = [name for name in FILES_SECTIONS if name not in sections]
    if missing:
        raise CollectionError(f"files capture is truncated; missing sections {missing}")
    return int(lines[0]), sections


def _hash_lines(lines: list[str], into: dict[str, str]) -> None:
    for line in lines:
        if line.startswith("\\"):
            raise CollectionError(f"sha1sum escaped a file name; refusing to guess its path: {line[:80]!r}")
        match = SHA1_LINE.fullmatch(line)
        if match is None:
            raise CollectionError(f"unparseable sha1sum line: {line[:80]!r}")
        path = _clean_path(match.group(2))
        if path in into:
            raise CollectionError(f"path listed twice by the host: {path}")
        into[path] = match.group(1)


def parse_files_capture(text: str) -> HostFiles:
    host_epoch, sections = _split_sections(text)
    sha1: dict[str, str] = {}
    _hash_lines(sections["SHA1"], sha1)
    _hash_lines(sections["COMPOSE_SHA1"], sha1)
    mtime: dict[str, int] = {}
    for line in sections["STAT"]:
        match = STAT_LINE.fullmatch(line)
        if match is None:
            raise CollectionError(f"unparseable stat line: {line[:80]!r}")
        mtime[_clean_path(match.group(3))] = int(match.group(1))
    if set(sha1) != set(mtime):
        differing = sorted(set(sha1) ^ set(mtime))
        raise CollectionError(
            f"hash and stat passes disagree on {len(differing)} paths (a file changed during the read): "
            f"{differing[:SAMPLE_LIMIT]}"
        )
    special: dict[str, str] = {}
    for line in sections["SPECIAL"]:
        match = SPECIAL_LINE.fullmatch(line)
        if match is None:
            raise CollectionError(f"unparseable special-entry line: {line[:80]!r}")
        special[_clean_path(match.group(2))] = match.group(1)
    return HostFiles(host_epoch=host_epoch, sha1=sha1, mtime=mtime, special=special)


@dataclass(frozen=True)
class Container:
    name: str
    image_id: str
    image_ref: str
    restart_policy: str
    restart_max: int
    stop_timeout_s: int | None
    status: str
    created: str
    started_at: str
    restart_count: int
    service: str
    config_files: str


def _int_field(value: str, label: str) -> int:
    try:
        return int(value)
    except ValueError as exc:
        raise CollectionError(f"container field {label} is not an integer: {value!r}") from exc


def parse_docker_capture(text: str) -> tuple[list[Container], dict[str, str]]:
    body, marker, image_text = text.partition("##IMAGES\n")
    if not marker:
        raise CollectionError("docker capture has no ##IMAGES section")
    containers: list[Container] = []
    for line in body.splitlines():
        if not line.strip():
            continue
        parts = line.split("|")
        if len(parts) != DOCKER_FIELD_COUNT:
            raise CollectionError(f"docker line has {len(parts)} fields, expected {DOCKER_FIELD_COUNT}")
        name, image_id, image_ref, policy, retries, stop, status, created, started, restarts, service, files = parts
        containers.append(
            Container(
                name=name.lstrip("/"),
                image_id=image_id,
                image_ref=image_ref,
                restart_policy=policy,
                restart_max=_int_field(retries, "restart_max"),
                stop_timeout_s=None if stop in ("<nil>", "") else _int_field(stop, "stop_timeout"),
                status=status,
                created=created,
                started_at=started,
                restart_count=_int_field(restarts, "restart_count"),
                service=service,
                config_files=files,
            )
        )
    if not containers:
        raise CollectionError("host reports no containers")
    images: dict[str, str] = {}
    for line in image_text.splitlines():
        if not line.strip():
            continue
        image_id, _, tags = line.partition("|")
        for tag in filter(None, tags.split(",")):
            images[tag] = image_id
    return containers, images


@dataclass(frozen=True)
class CommitFiles:
    sha: str
    sha1: dict[str, str]
    compose_text: str


def _git(repo_root: Path, args: list[str], stdin: bytes | None = None) -> bytes:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            input=stdin,
            capture_output=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CollectionError(f"git {args[0]} failed: {exc}") from exc
    if proc.returncode != 0:
        raise CollectionError(f"git {args[0]} exited {proc.returncode}: {proc.stderr.decode(errors='replace').strip()}")
    return proc.stdout


def _parse_tree(raw: bytes) -> list[tuple[str, str, str, str]]:
    entries = []
    for chunk in raw.split(b"\0"):
        if not chunk:
            continue
        meta, _, path = chunk.partition(b"\t")
        mode, kind, oid = meta.decode().split()
        entries.append((mode, kind, oid, path.decode("utf-8")))
    return entries


def _blob_contents(repo_root: Path, oids: list[str]) -> dict[str, bytes]:
    unique = list(dict.fromkeys(oids))
    data = _git(repo_root, ["cat-file", "--batch"], stdin=("\n".join(unique) + "\n").encode())
    contents: dict[str, bytes] = {}
    position = 0
    for oid in unique:
        newline = data.find(b"\n", position)
        header = data[position:newline].split() if newline >= 0 else []
        if len(header) != 3 or header[1] != b"blob":
            raise CollectionError(f"git cat-file gave no blob for {oid}")
        size = int(header[2])
        start = newline + 1
        contents[oid] = data[start : start + size]
        position = start + size + 1
    return contents


def read_commit_files(repo_root: Path, rev: str, compose_file: str = DEFAULT_COMPOSE_FILE) -> CommitFiles:
    sha = _git(repo_root, ["rev-parse", "--verify", f"{rev}^{{commit}}"]).decode().strip()
    entries = _parse_tree(_git(repo_root, ["ls-tree", "-r", "-z", sha, "--", *SCOPE_DIRS]))
    entries += [
        e for e in _parse_tree(_git(repo_root, ["ls-tree", "-z", sha])) if fnmatch.fnmatchcase(e[3], COMPOSE_GLOB)
    ]
    unsupported = [path for mode, _kind, _oid, path in entries if mode not in FILE_MODES]
    if unsupported:
        raise CollectionError(f"commit has non-regular entries in scope: {unsupported[:SAMPLE_LIMIT]}")
    contents = _blob_contents(repo_root, [oid for _mode, _kind, oid, _path in entries])
    by_oid = {oid: hashlib.sha1(body, usedforsecurity=False).hexdigest() for oid, body in contents.items()}
    compose_oids = [oid for _m, _k, oid, path in entries if path == compose_file]
    if not compose_oids:
        raise CollectionError(f"commit {sha[:12]} has no {compose_file}")
    return CommitFiles(
        sha=sha,
        sha1={path: by_oid[oid] for _mode, _kind, oid, path in entries},
        compose_text=contents[compose_oids[0]].decode("utf-8"),
    )


@dataclass(frozen=True)
class DeclaredService:
    name: str
    restart: str
    stop_timeout_s: int
    image_ref: str | None
    optional: bool


def normalise_restart(value: Any) -> str:
    if value is None or value is False or value == "":
        return "no"
    return str(value).strip().lower()


def parse_duration_seconds(value: Any, label: str) -> int:
    if isinstance(value, bool) or value is None:
        raise CollectionError(f"{label}: not a duration")
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    parts = DURATION_PART.findall(text)
    if not parts or "".join(number + unit for number, unit in parts) != text:
        raise CollectionError(f"{label}: cannot read duration {text!r}")
    return int(math.floor(sum(float(number) * DURATION_SECONDS[unit] for number, unit in parts)))


def resolve_image_reference(raw: str, label: str) -> str:
    """Resolve ${VAR:-default} to its default; a reference that still needs an environment value is unknowable."""
    resolved = IMAGE_DEFAULT.sub(lambda match: match.group(1), raw)
    if IMAGE_VARIABLE.search(resolved):
        raise CollectionError(f"{label}: image {raw!r} needs an environment value the check will not read")
    return resolved


def parse_declared_services(compose_text: str) -> dict[str, DeclaredService]:
    try:
        document = yaml.safe_load(compose_text)
    except yaml.YAMLError as exc:
        raise CollectionError(f"commit compose file is not valid YAML: {exc}") from exc
    services = document.get("services") if isinstance(document, dict) else None
    if not isinstance(services, dict) or not services:
        raise CollectionError("commit compose file declares no services")
    declared: dict[str, DeclaredService] = {}
    for name, spec in services.items():
        spec = spec if isinstance(spec, dict) else {}
        grace = spec.get("stop_grace_period")
        image = spec.get("image")
        declared[str(name)] = DeclaredService(
            name=str(name),
            restart=normalise_restart(spec.get("restart")),
            stop_timeout_s=(
                DOCKER_DEFAULT_STOP_TIMEOUT_S
                if grace is None
                else parse_duration_seconds(grace, f"{name}.stop_grace_period")
            ),
            image_ref=None if image is None else resolve_image_reference(str(image), f"{name}.image"),
            optional=bool(spec.get("profiles")),
        )
    return declared


@dataclass
class Finding:
    category: str
    kind: str
    subject: str
    observed: str
    expected: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)


def category_of(path: str) -> str:
    if path.startswith("src/"):
        return "src"
    if path.startswith("config/monitoring/"):
        return "monitoring"
    if path.startswith("config/"):
        return "config"
    if path.startswith("scripts/"):
        return "scripts"
    return "compose"


def _iso(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def file_findings(
    commit_sha1: dict[str, str], host: HostFiles, ledger: ledger_mod.Ledger, window_s: float
) -> tuple[list[Finding], dict[str, int]]:
    findings: list[Finding] = []
    for path in sorted(set(commit_sha1) | set(host.sha1)):
        wanted, found = commit_sha1.get(path), host.sha1.get(path)
        if found is None:
            findings.append(Finding(category_of(path), manifest_mod.KIND_ABSENT_ON_HOST, path, "absent", wanted))
        elif wanted is None:
            findings.append(Finding(category_of(path), manifest_mod.KIND_HOST_ONLY, path, found, "not in commit"))
        elif wanted != found:
            findings.append(Finding(category_of(path), manifest_mod.KIND_CONTENT_DIFFERS, path, found, wanted))
    for path, entry_type in sorted(host.special.items()):
        findings.append(
            Finding(category_of(path), manifest_mod.KIND_NON_REGULAR, path, f"type {entry_type}", "regular file")
        )
    first = ledger.first_epoch
    predating = 0
    for path in sorted(host.mtime):
        changed_at = host.mtime[path]
        if first is None or changed_at < first - ledger_mod.MINUTE_GRANULARITY_SLACK_S:
            predating += 1
            continue
        if ledger.covering_row(changed_at, window_s) is None:
            following = ledger.next_row_after(changed_at)
            detail: dict[str, Any] = {"modified_utc": _iso(changed_at)}
            if following is not None:
                detail["next_ledger_row_utc"] = following.at.strftime("%Y-%m-%dT%H:%M:%SZ")
                detail["next_ledger_row_commit"] = following.commit
            findings.append(
                Finding(category_of(path), manifest_mod.KIND_UNLEDGERED, path, host.sha1[path], None, detail)
            )
    return findings, {"files_predating_ledger": predating}


def _restart_text(container: Container) -> str:
    name = normalise_restart(container.restart_policy)
    if name == "on-failure" and container.restart_max:
        return f"on-failure:{container.restart_max}"
    return name


def _stop_text(seconds: int | None) -> str:
    return f"{DOCKER_DEFAULT_STOP_TIMEOUT_S}s (docker default)" if seconds is None else f"{seconds}s"


def runtime_findings(
    containers: list[Container],
    images: dict[str, str],
    declared: dict[str, DeclaredService],
    expected_config_files: str,
) -> tuple[list[Finding], list[str]]:
    findings: list[Finding] = []
    errors: list[str] = []
    kinds = manifest_mod
    for container in sorted(containers, key=lambda c: c.name):
        name = container.name
        spec = declared.get(container.service)
        if container.config_files != expected_config_files:
            findings.append(
                Finding("runtime", kinds.KIND_COMPOSE_SOURCE, name, container.config_files, expected_config_files)
            )
        current = images.get(container.image_ref)
        if current is None:
            errors.append(f"image {container.image_ref} of {name} is not in the host image listing")
        elif current != container.image_id:
            findings.append(Finding("runtime", kinds.KIND_IMAGE_STALE, name, container.image_id, current))
        findings.append(Finding("runtime", kinds.KIND_IMAGE_UNAPPROVED, name, container.image_id, None))
        if spec is None:
            observed = container.service or "no compose service label"
            findings.append(Finding("runtime", kinds.KIND_CONTAINER_UNDECLARED, name, observed, "a declared service"))
            continue
        if spec.image_ref is not None and spec.image_ref != container.image_ref:
            findings.append(Finding("runtime", kinds.KIND_IMAGE_REFERENCE, name, container.image_ref, spec.image_ref))
        if spec.restart != _restart_text(container):
            findings.append(Finding("runtime", kinds.KIND_RESTART_POLICY, name, _restart_text(container), spec.restart))
        effective = DOCKER_DEFAULT_STOP_TIMEOUT_S if container.stop_timeout_s is None else container.stop_timeout_s
        if effective != spec.stop_timeout_s:
            findings.append(
                Finding(
                    "runtime",
                    kinds.KIND_STOP_TIMEOUT,
                    name,
                    _stop_text(container.stop_timeout_s),
                    f"{spec.stop_timeout_s}s",
                )
            )
    running = {c.service for c in containers if c.status == "running"}
    not_running: dict[str, list[str]] = {}
    for container in containers:
        if container.status != "running":
            not_running.setdefault(container.service, []).append(f"{container.name} {container.status}")
    for service in sorted(set(declared) - running):
        if not declared[service].optional:
            observed = ", ".join(sorted(not_running[service])) if service in not_running else "no container"
            findings.append(Finding("runtime", kinds.KIND_CONTAINER_MISSING, service, observed, "running"))
    return findings, errors


def parse_docker_time(text: str) -> dt.datetime | None:
    return ledger_mod.parse_timestamp(re.sub(r"(\.\d{6})\d+", r"\1", text))


def classify(
    findings: list[Finding], manifest: manifest_mod.Manifest | None, today: dt.date
) -> tuple[list[dict[str, Any]], set[str]]:
    rows: list[dict[str, Any]] = []
    used: set[str] = set()
    for finding in sorted(findings, key=lambda f: (f.category, f.kind, f.subject)):
        decision = (
            manifest.decide(finding.kind, finding.subject, finding.observed, today)
            if manifest is not None
            else manifest_mod.Decision(False, None, "no readable manifest")
        )
        pin = manifest_mod.PIN_ANY if finding.kind in manifest_mod.PIN_FREE_KINDS else finding.observed
        row: dict[str, Any] = {
            "category": finding.category,
            "kind": finding.kind,
            "subject": finding.subject,
            "observed": finding.observed,
            "expected": finding.expected,
            "detail": finding.detail,
            "status": "approved" if decision.approved else "uncontrolled",
            "approval": decision.approval.summary() if decision.approval else None,
            "note": decision.note,
        }
        if decision.approval is not None:
            used.add(decision.approval.id)
        else:
            row["approval_template"] = {"kinds": [finding.kind], "subject": finding.subject, "pin": pin}
        rows.append(row)
    return rows, used


def _tally(rows: list[dict[str, Any]], key: str) -> dict[str, dict[str, int]]:
    table: dict[str, dict[str, int]] = {}
    for row in rows:
        counts = table.setdefault(row[key], {"approved": 0, "uncontrolled": 0})
        counts[row["status"]] += 1
    return {name: table[name] for name in sorted(table)}


def _observations(containers: list[Container], ledger: ledger_mod.Ledger) -> dict[str, Any]:
    last = ledger.last_epoch
    later = []
    for container in containers:
        started = parse_docker_time(container.started_at)
        if (
            last is not None
            and started is not None
            and started.timestamp() > last + ledger_mod.MINUTE_GRANULARITY_SLACK_S
        ):
            later.append({"container": container.name, "started_at": container.started_at})
    return {
        "containers": [
            {
                "name": c.name,
                "image_id": c.image_id,
                "image_ref": c.image_ref,
                "status": c.status,
                "created": c.created,
                "started_at": c.started_at,
                "restart_count": c.restart_count,
            }
            for c in sorted(containers, key=lambda c: c.name)
        ],
        "started_after_last_ledger_row": later,
    }


@dataclass(frozen=True)
class HostCheckConfig:
    repo_root: Path
    commit: str
    manifest_path: Path
    ssh_host: str = DEFAULT_SSH_HOST
    ssh_options: tuple[str, ...] = ()
    remote_root: str = DEFAULT_REMOTE_ROOT
    compose_file: str = DEFAULT_COMPOSE_FILE
    window_minutes: int = DEFAULT_LEDGER_WINDOW_MINUTES
    timeout_s: int = DEFAULT_SSH_TIMEOUT_S


@dataclass(frozen=True)
class HostCheckResult:
    report: dict[str, Any]
    capture: dict[str, Any] | None
    exit_code: int


def _stage(errors: list[str], name: str, action: Callable[[], Any]) -> Any:
    try:
        return action()
    except (CollectionError, manifest_mod.ManifestError) as exc:
        errors.append(f"{name}: {exc}")
        return None


def _clock_skew_error(capture: dict[str, Any], host: HostFiles) -> str | None:
    collected = capture.get("collected_at_epoch")
    if not isinstance(collected, (int, float)):
        return "capture has no collection time, so the host clock cannot be checked"
    skew = host.host_epoch - collected
    if abs(skew) > MAX_CLOCK_SKEW_S:
        return f"host clock differs from this machine by {skew:.0f}s; modification times cannot be compared"
    return None


def evaluate(
    config: HostCheckConfig,
    capture: dict[str, Any] | None,
    collection_error: str | None,
    now: dt.datetime,
) -> HostCheckResult:
    errors: list[str] = [] if collection_error is None else [collection_error]
    commit = _stage(errors, "commit", lambda: read_commit_files(config.repo_root, config.commit, config.compose_file))
    manifest = _stage(errors, "manifest", lambda: manifest_mod.load_manifest(config.manifest_path))
    host = containers = images = ledger = None
    if capture is not None:
        host = _stage(errors, "files", lambda: parse_files_capture(capture["files"]))
        docker = _stage(errors, "docker", lambda: parse_docker_capture(capture["docker"]))
        containers, images = docker if docker is not None else (None, None)
        ledger = ledger_mod.parse_ledger(capture["ledger"])
        if not ledger.rows:
            errors.append("ledger: no usable row, so no change can be matched to a deploy")
        skew = _clock_skew_error(capture, host) if host is not None else None
        if skew:
            errors.append(f"clock: {skew}")
    findings: list[Finding] = []
    extra: dict[str, Any] = {}
    window_s = config.window_minutes * 60
    if commit is not None and host is not None and ledger is not None and ledger.rows:
        found, extra = file_findings(commit.sha1, host, ledger, window_s)
        findings += found
    declared = _stage(errors, "compose", lambda: parse_declared_services(commit.compose_text)) if commit else None
    if declared is not None and containers is not None and images is not None:
        expected_files = f"{config.remote_root.rstrip('/')}/{config.compose_file}"
        found, runtime_errors = runtime_findings(containers, images, declared, expected_files)
        findings += found
        errors += [f"runtime: {message}" for message in runtime_errors]
    rows, used = classify(findings, manifest, now.date())
    report = _report(config, now, commit, manifest, rows, used, errors, extra, capture, containers, ledger, host)
    return HostCheckResult(report=report, capture=capture, exit_code=_exit_code(report))


def _exit_code(report: dict[str, Any]) -> int:
    if report["errors"]:
        return EXIT_UNKNOWN
    return EXIT_DRIFT if report["summary"]["uncontrolled"] else EXIT_PASS


def _report(
    config: HostCheckConfig,
    now: dt.datetime,
    commit: CommitFiles | None,
    manifest: manifest_mod.Manifest | None,
    rows: list[dict[str, Any]],
    used: set[str],
    errors: list[str],
    extra: dict[str, int],
    capture: dict[str, Any] | None,
    containers: list[Container] | None,
    ledger: ledger_mod.Ledger | None,
    host: HostFiles | None,
) -> dict[str, Any]:
    uncontrolled = [row for row in rows if row["status"] == "uncontrolled"]
    unauthorised = [row for row in uncontrolled if row["kind"] == manifest_mod.KIND_UNLEDGERED]
    today = now.date()
    soon = today + dt.timedelta(days=manifest_mod.EXPIRY_WARNING_DAYS)
    approvals = manifest.approvals if manifest is not None else ()
    status = "unknown" if errors else ("fail" if uncontrolled else "pass")
    return {
        "schema": SCHEMA,
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "status": status,
        "exit_code": EXIT_UNKNOWN if errors else (EXIT_DRIFT if uncontrolled else EXIT_PASS),
        "errors": errors,
        "commit": {"requested": config.commit, "sha": commit.sha if commit else None},
        "host": {
            "ssh_host": config.ssh_host,
            "remote_root": config.remote_root,
            "files_seen": len(host.sha1) if host else None,
            "commit_files": len(commit.sha1) if commit else None,
            "epoch": host.host_epoch if host else None,
        },
        "manifest": {
            "path": str(config.manifest_path),
            "sha256": manifest.sha256 if manifest else None,
            "approvals": len(approvals),
        },
        "ledger": {
            "window_minutes": config.window_minutes,
            "usable_rows": len(ledger.rows) if ledger else None,
            "skipped_rows": [{"line": n, "reason": why} for n, why in ledger.skipped] if ledger else [],
            "first_row_utc": _iso(ledger.first_epoch) if ledger and ledger.first_epoch else None,
            "last_row_utc": _iso(ledger.last_epoch) if ledger and ledger.last_epoch else None,
            **extra,
        },
        "summary": {
            "uncontrolled": len(uncontrolled),
            "approved": len(rows) - len(uncontrolled),
            "unauthorised_deployments": len(unauthorised),
            "by_category": _tally(rows, "category"),
            "by_kind": _tally(rows, "kind"),
        },
        "unauthorised_deployments": unauthorised,
        "findings": rows,
        "approvals_unused": sorted(a.id for a in approvals if a.id not in used),
        "approvals_expiring": sorted(a.id for a in approvals if a.id in used and a.expires <= soon),
        "observations": _observations(containers, ledger) if containers is not None and ledger is not None else {},
    }


def run_host_check(
    config: HostCheckConfig,
    now: dt.datetime,
    runner: SshRunner = run_ssh,
    clock: Callable[[], float] | None = None,
    replay: dict[str, Any] | None = None,
) -> HostCheckResult:
    """Collect over ssh (or replay a saved capture) and evaluate. Never raises for an unreadable host."""
    if replay is not None:
        return evaluate(config, replay, None, now)
    tick = clock if clock is not None else (lambda: dt.datetime.now(dt.timezone.utc).timestamp())
    try:
        capture = collect_capture(
            config.ssh_host, config.ssh_options, config.remote_root, runner, config.timeout_s, tick
        )
    except CollectionError as exc:
        return evaluate(config, None, f"collection: {exc}", now)
    return evaluate(config, capture, None, now)
