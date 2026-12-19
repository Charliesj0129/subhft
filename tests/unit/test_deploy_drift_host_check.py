"""The read-only host drift check: manifest approvals, ledger matching, hash pitfalls, fail-closed state.

The ssh runner is faked and the commit side is a real temporary git repository, so these tests drive the real
parsers, the real blob hashing and the real report builder.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import importlib.util
import json
import random
import re
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import deploy_drift_host as host
import deploy_drift_ledger as ledger_mod
import deploy_drift_manifest as manifest_mod

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
LEDGER_FIRST = dt.datetime(2026, 12, 10, 0, 0, 0, tzinfo=UTC)
ENGINE_ID = "sha256:" + "a" * 64
DB_ID = "sha256:" + "b" * 64
COMPOSE = """\
services:
  engine:
    image: ${APP_IMAGE:-app:latest}
    restart: always
    stop_grace_period: 100s
  db:
    image: db:1
    restart: unless-stopped
  tool:
    image: app:latest
    profiles: [maintenance]
"""
COMMIT_FILES = {
    "src/app/a.py": "a = 1\n",
    "config/c.yaml": "c: 1\n",
    "scripts/s.sh": "echo s\n",
    "docker-compose.yml": COMPOSE,
}


def git(repo: Path, *args: str) -> str:
    env = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "PATH": "/usr/bin:/bin",
    }
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, env=env).stdout


def make_repo(tmp_path: Path, files: dict[str, str]) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q")
    for name, content in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode())
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "fixture")
    return repo, git(repo, "rev-parse", "HEAD").strip()


def sha1_hex(text: str) -> str:
    return hashlib.sha1(text.encode(), usedforsecurity=False).hexdigest()


def files_text(
    entries: dict[str, tuple[str, int]], special: dict[str, str] | None = None, epoch: int | None = None
) -> str:
    lines = [str(int(NOW.timestamp()) if epoch is None else epoch)]
    compose = {p: v for p, v in entries.items() if p.startswith("docker-compose")}
    scoped = {p: v for p, v in entries.items() if p not in compose}
    lines.append("##SHA1")
    lines += [f"{sha1_hex(c)}  {p}" for p, (c, _m) in scoped.items()]
    lines.append("##COMPOSE_SHA1")
    lines += [f"{sha1_hex(c)}  ./{p}" for p, (c, _m) in compose.items()]
    lines.append("##STAT")
    lines += [f"{m} {len(c)} {p}" for p, (c, m) in scoped.items()]
    lines += [f"{m} {len(c)} ./{p}" for p, (c, m) in compose.items()]
    lines.append("##SPECIAL")
    lines += [f"{kind} {p}" for p, kind in (special or {}).items()]
    lines.append("##END")
    return "\n".join(lines) + "\n"


def docker_line(
    name: str,
    image_id: str,
    ref: str,
    *,
    restart: str = "always",
    stop: str = "<nil>",
    service: str | None = None,
    files: str = "/home/charl/subhft/docker-compose.yml",
    started: str = "2026-12-10T00:00:30.123456789Z",
    status: str = "running",
) -> str:
    fields = [
        f"/{name}",
        image_id,
        ref,
        restart,
        "0",
        stop,
        status,
        "2026-12-01T00:00:00Z",
        started,
        "0",
        name if service is None else service,
        files,
    ]
    return "|".join(fields)


def docker_text(lines: list[str], images: dict[str, str]) -> str:
    return "\n".join(lines) + "\n##IMAGES\n" + "\n".join(f"{i}|{t}" for t, i in images.items()) + "\n"


def default_docker() -> str:
    lines = [
        docker_line("engine", ENGINE_ID, "app:latest", stop="100"),
        docker_line("db", DB_ID, "db:1", restart="unless-stopped"),
    ]
    return docker_text(lines, {"app:latest": ENGINE_ID, "db:1": DB_ID})


def default_files(**overrides: tuple[str, int]) -> dict[str, tuple[str, int]]:
    old = int(LEDGER_FIRST.timestamp()) - 86400
    entries = {path: (content, old) for path, content in COMMIT_FILES.items()}
    entries.update(overrides)
    return entries


def ledger_text(*rows: tuple[str, str, str]) -> str:
    return "\n".join("\t".join([at, commit, cls, "1", "yes", "-", "summary"]) for at, commit, cls in rows) + "\n"


def default_ledger() -> str:
    return "# header\n" + ledger_text((LEDGER_FIRST.strftime("%Y-%m-%dT%H:%M:%SZ"), "abc123", "A"))


def manifest_text(*entries: str) -> str:
    return "version: 1\napprovals:\n" + "".join(entries) if entries else "version: 1\napprovals: []\n"


def approval(
    id_: str, kinds: str, subject: str, pin: str, *, expires: str = "2027-01-31", on: str = "2026-12-01"
) -> str:
    return (
        f"  - id: {id_}\n    kinds: [{kinds}]\n    subject: {subject}\n    pin: {pin}\n"
        f"    reason: a long enough reason\n    approved_by: tester\n    approved_on: {on}\n    expires: {expires}\n"
    )


IMAGE_APPROVALS = (
    approval("img-engine", "image_id_unapproved", "engine", ENGINE_ID),
    approval("img-db", "image_id_unapproved", "db", DB_ID),
)


class Env:
    def __init__(self, tmp_path: Path, manifest: str | None = None):
        self.repo, self.sha = make_repo(tmp_path, COMMIT_FILES)
        self.manifest_path = tmp_path / "approved.yaml"
        self.manifest_path.write_text(manifest if manifest is not None else manifest_text(*IMAGE_APPROVALS))
        self.files = files_text(default_files())
        self.docker = default_docker()
        self.ledger = default_ledger()
        self.calls: list[list[str]] = []
        self.fail: dict[str, host.RemoteOutput] = {}

    def runner(self, argv, timeout_s):
        self.calls.append(list(argv))
        command = argv[-1]
        stage = "files" if "sha1sum" in command else "docker" if "docker inspect" in command else "ledger"
        if stage in self.fail:
            return self.fail[stage]
        return host.RemoteOutput(0, {"files": self.files, "docker": self.docker, "ledger": self.ledger}[stage], "")

    def config(self, **kwargs) -> host.HostCheckConfig:
        return host.HostCheckConfig(repo_root=self.repo, commit="HEAD", manifest_path=self.manifest_path, **kwargs)

    def run(self, **kwargs) -> host.HostCheckResult:
        return host.run_host_check(self.config(**kwargs), NOW, runner=self.runner, clock=lambda: NOW.timestamp())


def kinds_of(result: host.HostCheckResult, status: str = "uncontrolled") -> set[tuple[str, str]]:
    return {(f["kind"], f["subject"]) for f in result.report["findings"] if f["status"] == status}


def test_clean_host_with_approved_images_passes(tmp_path):
    env = Env(tmp_path)
    result = env.run()
    assert result.report["errors"] == []
    assert (result.report["status"], result.exit_code) == ("pass", 0)
    assert result.report["summary"]["approved"] == 2
    assert result.report["commit"]["sha"] == env.sha


def test_image_ids_with_no_approval_are_uncontrolled(tmp_path):
    result = Env(tmp_path, manifest_text()).run()
    assert result.exit_code == 1
    assert kinds_of(result) == {("image_id_unapproved", "engine"), ("image_id_unapproved", "db")}
    template = next(f for f in result.report["findings"] if f["subject"] == "engine")["approval_template"]
    assert template == {"kinds": ["image_id_unapproved"], "subject": "engine", "pin": ENGINE_ID}


def test_changed_image_id_is_not_covered_by_the_old_pin(tmp_path):
    env = Env(tmp_path)
    new_id = "sha256:" + "c" * 64
    env.docker = docker_text(
        [
            docker_line("engine", new_id, "app:latest", stop="100"),
            docker_line("db", DB_ID, "db:1", restart="unless-stopped"),
        ],
        {"app:latest": new_id, "db:1": DB_ID},
    )
    result = env.run()
    assert result.exit_code == 1
    assert kinds_of(result) == {("image_id_unapproved", "engine")}


def test_container_running_an_image_the_tag_no_longer_points_at_is_stale(tmp_path):
    env = Env(tmp_path)
    env.docker = docker_text(
        [
            docker_line("engine", ENGINE_ID, "app:latest", stop="100"),
            docker_line("db", DB_ID, "db:1", restart="unless-stopped"),
        ],
        {"app:latest": "sha256:" + "d" * 64, "db:1": DB_ID},
    )
    assert ("image_stale", "engine") in kinds_of(env.run())


def test_stop_timeout_restart_policy_and_image_reference_drift_are_found(tmp_path):
    env = Env(tmp_path)
    env.docker = docker_text(
        [
            docker_line("engine", ENGINE_ID, "app:other", restart="no", stop="<nil>"),
            docker_line("db", DB_ID, "db:1", restart="unless-stopped"),
        ],
        {"app:other": ENGINE_ID, "db:1": DB_ID},
    )
    found = kinds_of(env.run())
    assert ("stop_timeout_differs", "engine") in found
    assert ("restart_policy_differs", "engine") in found
    assert ("image_reference_differs", "engine") in found


def test_undeclared_container_missing_service_and_foreign_compose_file(tmp_path):
    env = Env(tmp_path)
    env.docker = docker_text(
        [
            docker_line("engine", ENGINE_ID, "app:latest", stop="100", files="/elsewhere/docker-compose.yml"),
            docker_line("stray", DB_ID, "db:1", service="stray"),
        ],
        {"app:latest": ENGINE_ID, "db:1": DB_ID},
    )
    found = kinds_of(env.run())
    assert ("compose_source_differs", "engine") in found
    assert ("container_undeclared", "stray") in found
    assert ("container_missing", "db") in found
    assert ("container_missing", "tool") not in found


@pytest.mark.parametrize("status", ["exited", "created", "dead", "paused", "restarting"])
def test_a_required_container_that_is_not_running_is_a_finding_not_a_present_service(tmp_path, status):
    env = Env(tmp_path)
    env.docker = docker_text(
        [
            docker_line("engine", ENGINE_ID, "app:latest", stop="100"),
            docker_line("db", DB_ID, "db:1", restart="unless-stopped", status=status),
        ],
        {"app:latest": ENGINE_ID, "db:1": DB_ID},
    )
    result = env.run()
    assert ("container_missing", "db") in kinds_of(result)
    assert ("container_missing", "engine") not in kinds_of(result)
    row = next(f for f in result.report["findings"] if f["kind"] == "container_missing")
    assert row["observed"] == f"db {status}" and row["expected"] == "running"
    assert result.exit_code == 1


def test_a_service_with_one_running_and_one_exited_container_is_present(tmp_path):
    env = Env(tmp_path)
    env.docker = docker_text(
        [
            docker_line("engine", ENGINE_ID, "app:latest", stop="100"),
            docker_line("db", DB_ID, "db:1", restart="unless-stopped"),
            docker_line("db_old", DB_ID, "db:1", restart="unless-stopped", service="db", status="exited"),
        ],
        {"app:latest": ENGINE_ID, "db:1": DB_ID},
    )
    assert ("container_missing", "db") not in kinds_of(env.run())


def test_an_exited_optional_service_container_is_not_a_finding(tmp_path):
    env = Env(tmp_path)
    env.docker = docker_text(
        [
            docker_line("engine", ENGINE_ID, "app:latest", stop="100"),
            docker_line("db", DB_ID, "db:1", restart="unless-stopped"),
            docker_line("tool", ENGINE_ID, "app:latest", service="tool", status="exited"),
        ],
        {"app:latest": ENGINE_ID, "db:1": DB_ID},
    )
    assert ("container_missing", "tool") not in kinds_of(env.run())


def test_content_host_only_and_absent_files_are_classified(tmp_path):
    env = Env(tmp_path)
    old = int(LEDGER_FIRST.timestamp()) - 86400
    entries = default_files(**{"src/app/a.py": ("a = 2\n", old), "src/app/extra.py": ("x\n", old)})
    del entries["scripts/s.sh"]
    env.files = files_text(entries)
    found = kinds_of(env.run())
    assert {
        ("content_differs", "src/app/a.py"),
        ("host_only", "src/app/extra.py"),
        ("absent_on_host", "scripts/s.sh"),
    } <= found


def test_symlink_or_special_entry_in_scope_is_uncontrolled(tmp_path):
    env = Env(tmp_path)
    env.files = files_text(default_files(), special={"src/app/link.py": "l"})
    assert ("non_regular_entry", "src/app/link.py") in kinds_of(env.run())


def test_file_changed_after_the_ledger_started_with_no_row_is_an_unauthorised_deployment(tmp_path):
    env = Env(tmp_path)
    changed = int((LEDGER_FIRST + dt.timedelta(days=3)).timestamp())
    env.files = files_text(default_files(**{"src/app/a.py": (COMMIT_FILES["src/app/a.py"], changed)}))
    result = env.run()
    assert result.exit_code == 1
    names = [row["subject"] for row in result.report["unauthorised_deployments"]]
    assert names == ["src/app/a.py"]
    assert result.report["summary"]["unauthorised_deployments"] == 1
    assert "src/app/a.py" not in {f["subject"] for f in result.report["findings"] if f["kind"] == "content_differs"}


def test_a_matching_ledger_row_accounts_for_the_change(tmp_path):
    env = Env(tmp_path)
    changed = LEDGER_FIRST + dt.timedelta(days=3)
    row_at = changed + dt.timedelta(minutes=20)
    env.files = files_text(default_files(**{"src/app/a.py": (COMMIT_FILES["src/app/a.py"], int(changed.timestamp()))}))
    env.ledger = default_ledger() + ledger_text((row_at.strftime("%Y-%m-%dT%H:%M:%SZ"), "abc", "A"))
    assert env.run().exit_code == 0


def test_a_row_written_after_the_window_does_not_account_for_the_change(tmp_path):
    env = Env(tmp_path)
    changed = LEDGER_FIRST + dt.timedelta(days=3)
    late = changed + dt.timedelta(minutes=61)
    env.files = files_text(default_files(**{"src/app/a.py": (COMMIT_FILES["src/app/a.py"], int(changed.timestamp()))}))
    env.ledger = default_ledger() + ledger_text((late.strftime("%Y-%m-%dT%H:%M:%SZ"), "abc", "A"))
    assert env.run().exit_code == 1
    assert env.run(window_minutes=90).exit_code == 0


def test_a_verify_row_does_not_account_for_a_change(tmp_path):
    env = Env(tmp_path)
    changed = LEDGER_FIRST + dt.timedelta(days=3)
    row_at = (changed + dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    env.files = files_text(default_files(**{"src/app/a.py": (COMMIT_FILES["src/app/a.py"], int(changed.timestamp()))}))
    env.ledger = default_ledger() + ledger_text((row_at, "abc", "verify"))
    assert env.run().exit_code == 1


def test_files_older_than_the_ledger_are_not_called_unauthorised(tmp_path):
    result = Env(tmp_path).run()
    assert result.report["ledger"]["files_predating_ledger"] == 4
    assert result.report["unauthorised_deployments"] == []


def test_approval_covers_a_regenerated_file_until_it_expires(tmp_path):
    changed = int((LEDGER_FIRST + dt.timedelta(days=3)).timestamp())
    kinds = "content_differs, unledgered_change"
    live = approval("regen", kinds, "config/c.yaml", "any", expires="2027-01-31")
    expired = approval("regen", kinds, "config/c.yaml", "any", expires="2026-12-16", on="2026-12-01")
    for manifest, code in ((live, 0), (expired, 1)):
        env = Env(tmp_path / str(code), manifest_text(*IMAGE_APPROVALS, manifest))
        env.files = files_text(default_files(**{"config/c.yaml": ("c: 2\n", changed)}))
        result = env.run()
        assert result.exit_code == code
    assert any("expired" in (f["note"] or "") for f in result.report["findings"] if f["subject"] == "config/c.yaml")


def test_pinned_approval_stops_covering_a_file_edited_again(tmp_path):
    pinned = approval("one-off", "content_differs", "config/c.yaml", sha1_hex("c: 2\n"))
    env = Env(tmp_path, manifest_text(*IMAGE_APPROVALS, pinned))
    env.files = files_text(default_files(**{"config/c.yaml": ("c: 2\n", 0)}))
    assert env.run().exit_code == 0
    env.files = files_text(default_files(**{"config/c.yaml": ("c: 3\n", 0)}))
    assert env.run().exit_code == 1


def test_unreachable_host_is_unknown_never_a_pass(tmp_path):
    env = Env(tmp_path)
    env.fail["files"] = host.RemoteOutput(255, "", "ssh: connect to host theshow: Connection timed out\n")
    result = env.run()
    assert (result.report["status"], result.exit_code) == ("unknown", 2)
    assert "collection: files" in result.report["errors"][0]


def test_ssh_timeout_or_missing_ssh_is_unknown(tmp_path):
    env = Env(tmp_path)

    def boom(argv, timeout_s):
        raise host.CollectionError("ssh failed: TimeoutExpired")

    result = host.run_host_check(env.config(), NOW, runner=boom, clock=lambda: NOW.timestamp())
    assert result.exit_code == 2 and result.report["status"] == "unknown"


@pytest.mark.parametrize("stage", ["files", "docker", "ledger"])
def test_any_failing_stage_is_unknown(tmp_path, stage):
    env = Env(tmp_path)
    env.fail[stage] = host.RemoteOutput(1, "", "boom\n")
    assert env.run().exit_code == 2


def test_truncated_capture_is_unknown(tmp_path):
    env = Env(tmp_path)
    env.files = env.files.replace("##END\n", "")
    result = env.run()
    assert result.exit_code == 2
    assert any("truncated" in e for e in result.report["errors"])


def test_empty_ledger_is_unknown_because_nothing_can_be_matched(tmp_path):
    env = Env(tmp_path)
    env.ledger = "# only a header\n"
    assert env.run().exit_code == 2


def test_no_containers_is_unknown(tmp_path):
    env = Env(tmp_path)
    env.docker = "##IMAGES\n"
    assert env.run().exit_code == 2


def test_host_clock_far_from_this_machine_is_unknown(tmp_path):
    env = Env(tmp_path)
    env.files = files_text(default_files(), epoch=int(NOW.timestamp()) + 3600)
    result = env.run()
    assert result.exit_code == 2
    assert any(e.startswith("clock:") for e in result.report["errors"])


def test_unreadable_or_invalid_manifest_is_unknown_and_approves_nothing(tmp_path):
    for number, body in enumerate(
        ("version: 2\napprovals: []\n", ": not yaml : [", "version: 1\napprovals:\n  - id: x\n")
    ):
        env = Env(tmp_path / str(number), body)
        result = env.run()
        assert result.exit_code == 2
        assert result.report["summary"]["approved"] == 0
    env.manifest_path.unlink()
    assert env.run().exit_code == 2


def test_unknown_commit_is_unknown(tmp_path):
    env = Env(tmp_path)
    result = host.run_host_check(
        host.HostCheckConfig(repo_root=env.repo, commit="no-such-ref", manifest_path=env.manifest_path),
        NOW,
        runner=env.runner,
        clock=lambda: NOW.timestamp(),
    )
    assert result.exit_code == 2


def test_replaying_a_saved_capture_gives_the_same_verdict(tmp_path):
    env = Env(tmp_path, manifest_text())
    live = env.run()
    replayed = host.run_host_check(env.config(), NOW, replay=live.capture)
    assert replayed.report["findings"] == live.report["findings"]
    assert replayed.exit_code == live.exit_code == 1


def test_the_ssh_calls_start_with_ssh_theshow_and_write_nothing(tmp_path):
    env = Env(tmp_path)
    env.run()
    assert [call[:2] for call in env.calls] == [["ssh", "theshow"]] * 3
    for call in env.calls:
        command = call[2]
        assert ">" not in command
        assert not re.search(r"(^|[\s;&|(])(rm|mv|cp|tee|touch|mkdir|chmod|chown|dd|ln|truncate)\s", command)
        assert "sed -i" not in command and "--force" not in command


def test_ssh_options_go_before_the_host(tmp_path):
    env = Env(tmp_path)
    env.run(ssh_options=("-oBatchMode=yes",))
    assert env.calls[0][:3] == ["ssh", "-oBatchMode=yes", "theshow"]


def test_the_docker_command_never_asks_for_the_environment():
    command = host.docker_command()
    assert "Env" not in command and "env" not in command.lower().replace("environment", "")
    for match in re.finditer(r"docker (image )?inspect", command):
        assert command[match.end() :].lstrip().startswith("--format")


def test_remote_commands_pin_the_locale_and_never_feed_sha1sum_an_empty_list():
    command = host.files_command("/home/charl/subhft")
    assert "export LC_ALL=C" in command
    assert command.count("xargs -0 -r") == command.count("xargs")


def test_remote_root_with_shell_characters_is_refused():
    with pytest.raises(host.CollectionError):
        host.files_command("/srv/x; rm -rf /")


def test_commit_hashes_are_plain_sha1_not_git_blob_ids(tmp_path):
    repo, sha = make_repo(tmp_path, COMMIT_FILES)
    commit = host.read_commit_files(repo, sha)
    blob_id = git(repo, "hash-object", str(repo / "src/app/a.py")).strip()
    assert commit.sha1["src/app/a.py"] == sha1_hex("a = 1\n")
    assert commit.sha1["src/app/a.py"] != blob_id
    assert set(commit.sha1) == set(COMMIT_FILES)


def test_hash_comparison_does_not_depend_on_line_order_or_locale_sort():
    extra = {"scripts/\xe4.sh": ("z\n", 0), "src/app/B.py": ("b\n", 0), "src/app/a_b.py": ("c\n", 0)}
    lines = files_text(default_files(**extra)).splitlines()
    buckets: dict[str, list[str]] = {}
    section = ""
    for line in lines[1:]:
        if line.startswith("##"):
            section = line
            buckets[section] = []
        else:
            buckets[section].append(line)
    for rows in buckets.values():
        random.Random(3).shuffle(rows)
    reordered = lines[:1] + [item for name, rows in buckets.items() for item in [name, *rows]]
    original = host.parse_files_capture("\n".join(lines) + "\n")
    assert original == host.parse_files_capture("\n".join(reordered) + "\n")
    assert "scripts/\xe4.sh" in original.sha1


def test_commit_with_a_symlink_in_scope_is_refused(tmp_path):
    repo, _ = make_repo(tmp_path, COMMIT_FILES)
    (repo / "src" / "app" / "link.py").symlink_to("a.py")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "link")
    with pytest.raises(host.CollectionError):
        host.read_commit_files(repo, "HEAD")


def test_commit_without_the_compose_file_is_refused(tmp_path):
    repo, sha = make_repo(tmp_path, {"src/app/a.py": "a\n"})
    with pytest.raises(host.CollectionError):
        host.read_commit_files(repo, sha)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "notanepoch\n##SHA1\n##END\n",
        "1\n##SHA1\n\\abc  x\n##COMPOSE_SHA1\n##STAT\n##SPECIAL\n##END\n",
        "1\n##SHA1\nnothex  src/a\n##COMPOSE_SHA1\n##STAT\n##SPECIAL\n##END\n",
        "1\n##SHA1\n" + "a" * 40 + "  src/a\n##COMPOSE_SHA1\n##STAT\n##SPECIAL\n##END\n",
    ],
)
def test_malformed_files_captures_are_refused(text):
    with pytest.raises(host.CollectionError):
        host.parse_files_capture(text)


@pytest.mark.parametrize("text", ["", "a|b\n##IMAGES\n", "x|y|z\n"])
def test_malformed_docker_captures_are_refused(text):
    with pytest.raises(host.CollectionError):
        host.parse_docker_capture(text)


def test_declared_services_read_restart_durations_defaults_and_merge_keys():
    declared = host.parse_declared_services(
        "x-common: &common\n  restart: 'no'\nservices:\n  a:\n    <<: *common\n    stop_grace_period: 1m30s\n"
        "    image: ${I:-img:1}\n  b:\n    restart: no\n    profiles: [p]\n"
    )
    assert declared["a"].restart == "no" and declared["a"].stop_timeout_s == 90 and declared["a"].image_ref == "img:1"
    assert declared["b"].restart == "no" and declared["b"].optional and declared["b"].stop_timeout_s == 10


def test_declared_image_that_needs_an_environment_value_is_refused():
    with pytest.raises(host.CollectionError):
        host.parse_declared_services("services:\n  a:\n    image: ${REQUIRED}\n")


@pytest.mark.parametrize(
    "text, ok",
    [
        ("2026-12-17T06:43:03Z", True),
        ("2026-08-24T23:12+08:00", True),
        ("2026-11-10T06:15:41.033246+00:00", True),
        ("2026-12-17T06:43:03", False),
        ("not a time", False),
    ],
)
def test_ledger_timestamps_must_carry_a_zone(text, ok):
    assert (ledger_mod.parse_timestamp(text) is not None) is ok


def test_ledger_skips_comments_and_bad_rows_but_keeps_the_rest():
    text = "# c\n\n2026-12-01T00:00:00Z\tabc\tA\n2026-12-02T00:00:00\tdef\tA\njunk\n2026-12-03T00:00:00Z\tghi\tverify\n"
    ledger = ledger_mod.parse_ledger(text)
    assert [row.commit for row in ledger.rows] == ["abc"]
    assert [line for line, _ in ledger.skipped] == [4, 5]


def entry(**fields: str) -> str:
    base = {
        "id": "a",
        "kinds": "[host_only]",
        "subject": "a/b.py",
        "pin": "any",
        "reason": "long enough reason",
        "approved_by": "t",
        "approved_on": "2026-12-01",
        "expires": "2026-12-02",
    }
    base.update(fields)
    return "version: 1\napprovals:\n  - {" + ", ".join(f"{k}: {v}" for k, v in base.items()) + "}\n"


@pytest.mark.parametrize(
    "text, message",
    [
        (entry(kinds="[nope]"), "unknown kinds"),
        (entry(kinds="[content_differs]", subject="'scripts/*'"), "wildcard"),
        (entry(kinds="[absent_on_host]", subject="'scripts/*'"), "leading path parts"),
        (entry(kinds="[absent_on_host]", subject="scripts/x.py", pin="abc"), "pin"),
        (entry(expires="2027-12-02"), "at most"),
        (entry(approved_on="2026-12-03"), "before"),
        (entry(reason="short"), "reason"),
        (entry(extra="1"), "unknown keys"),
        (entry(subject="/abs/b.py"), "relative"),
        (entry(expires="forever"), "date"),
        ("version: 1\n", "exactly the keys"),
    ],
)
def test_manifest_schema_rejects(text, message):
    with pytest.raises(manifest_mod.ManifestError, match=message):
        manifest_mod.parse_manifest(text.encode())


def test_manifest_rejects_duplicate_ids():
    body = entry() + "  - {id: a, kinds: [host_only], subject: a/c.py, pin: any, reason: long enough reason, "
    body += "approved_by: t, approved_on: 2026-12-01, expires: 2026-12-02}\n"
    with pytest.raises(manifest_mod.ManifestError, match="duplicate"):
        manifest_mod.parse_manifest(body.encode())


def test_a_wildcard_approval_covers_absent_files_under_its_prefix_only():
    manifest = manifest_mod.parse_manifest(
        manifest_text(approval("roadmap", "absent_on_host", "'scripts/roadmap/*'", "any")).encode()
    )
    day = dt.date(2026, 12, 17)
    assert manifest.decide("absent_on_host", "scripts/roadmap/x.py", "absent", day).approved
    assert not manifest.decide("absent_on_host", "scripts/other.py", "absent", day).approved
    assert not manifest.decide("content_differs", "scripts/roadmap/x.py", "abc", day).approved


def test_the_shipped_manifest_loads_and_is_not_a_blanket_approval():
    manifest = manifest_mod.load_manifest(SCRIPTS.parent / "ops" / "deploy_drift" / "approved_drift.yaml")
    assert {a.subject for a in manifest.approvals} == {"config/symbols.yaml", "config/contracts.json"}
    assert all(not a.is_glob and a.expires > a.approved_on for a in manifest.approvals)


def _load_guard():
    spec = importlib.util.spec_from_file_location("deploy_drift_guard_hostcheck", SCRIPTS / "deploy_drift_guard.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_cli_replay_prints_json_writes_a_private_report_and_exits_with_the_verdict(tmp_path, capsys):
    env = Env(tmp_path, manifest_text())
    capture = tmp_path / "capture.json"
    capture.write_text(json.dumps(env.run().capture))
    out = tmp_path / "out"
    code = _load_guard().main(
        [
            "host-check",
            "--commit",
            "HEAD",
            "--project-root",
            str(env.repo),
            "--manifest",
            str(env.manifest_path),
            "--output-dir",
            str(out),
            "--replay",
            str(capture),
        ]
    )
    printed = json.loads(capsys.readouterr().out)
    assert code == 1 and printed["status"] == "fail" and printed["schema"] == "deploy-host-drift/1"
    written = list((out / "host_checks").glob("host_check_*.json"))
    assert len(written) == 1 and (written[0].stat().st_mode & 0o777) == 0o600


def test_cli_unreadable_replay_file_is_exit_2(tmp_path):
    env = Env(tmp_path)
    code = _load_guard().main(
        ["host-check", "--commit", "HEAD", "--project-root", str(env.repo), "--replay", str(tmp_path / "missing.json")]
    )
    assert code == 2


def test_cli_rejects_unknown_flags_with_exit_2():
    with pytest.raises(SystemExit) as raised:
        _load_guard().main(["host-check", "--no-such-flag-xyz"])
    assert raised.value.code == 2
