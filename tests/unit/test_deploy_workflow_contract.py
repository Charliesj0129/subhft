"""Contract for the deployment-facing workflows: they fail closed and publish only attested images.

deploy.yml builds one image, scans it before anything is pushed, pushes it, attests build provenance
for the pushed digest and verifies that attestation. It cannot reach a host: the SSH deploy and staging
jobs were removed because they contradicted docs/runbooks/deployment.md (path, `compose up -d` recreates
the engine and destroys its writable layer, no D0/D0a/D3/D4/D6a/D9/D10), exited 0 when their secrets were
missing, and had never run. Production deploys stay manual, per the runbook.

The Trivy gate keeps ignore-unfixed because the Debian base carries HIGH/CRITICAL CVEs with no fixed
version; the gate re-arms as soon as a fix ships. Relaxing severity or exit-code is not allowed here.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
GITHUB = ROOT / ".github"
WORKFLOWS = GITHUB / "workflows"
DEPLOY = WORKFLOWS / "deploy.yml"
CANARY = WORKFLOWS / "canary-deploy.yml"
DOCKER_BUILD = WORKFLOWS / "docker-build.yml"
SCOPED = (DEPLOY, CANARY, DOCKER_BUILD)

ATTEST_ACTION = "actions/attest-build-provenance"
FULL_SHA = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
EXPRESSION = re.compile(r"\$\{\{")
HOST_COMMAND = re.compile(r"(?<![\w./-])(ssh|scp|rsync|sftp|ssh-keyscan)(?![\w-])")
HOST_SECRET = re.compile(r"secrets\.(?:DEPLOY|STAGING)_\w+")
OTHER_SECRET = re.compile(r"secrets\.(?!GITHUB_TOKEN\b)\w+")
PUBLISH_PERMISSIONS = {"contents": "read", "packages": "write", "id-token": "write", "attestations": "write"}


def _load(path: Path) -> dict[str, Any]:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(doc, dict), path
    return doc


def _triggers(doc: dict[str, Any]) -> Any:
    return doc["on"] if "on" in doc else doc[True]


def _all_yaml_files() -> list[Path]:
    return sorted([*WORKFLOWS.glob("*.yml"), *GITHUB.glob("actions/*/action.yml")])


def _run_scripts(doc: dict[str, Any]) -> list[str]:
    steps = [step for job in doc.get("jobs", {}).values() for step in job.get("steps", [])]
    steps += doc.get("runs", {}).get("steps", [])
    return [str(step["run"]) for step in steps if "run" in step]


def _publish() -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    doc = _load(DEPLOY)
    assert list(doc["jobs"]) == ["publish"]
    job = doc["jobs"]["publish"]
    return doc, job, job["steps"]


def _position(steps: list[dict[str, Any]], step_id: str) -> int:
    matches = [index for index, step in enumerate(steps) if step.get("id") == step_id]
    assert len(matches) == 1, step_id
    return matches[0]


def _step(steps: list[dict[str, Any]], step_id: str) -> dict[str, Any]:
    return steps[_position(steps, step_id)]


def _mentions(step: dict[str, Any], text: str) -> bool:
    return text in yaml.safe_dump(step)


@pytest.mark.parametrize("path", SCOPED, ids=lambda path: path.name)
def test_no_run_script_interpolates_an_expression(path: Path) -> None:
    for script in _run_scripts(_load(path)):
        assert not EXPRESSION.search(script), script


@pytest.mark.parametrize("path", SCOPED, ids=lambda path: path.name)
def test_every_action_is_pinned_to_a_full_commit(path: Path) -> None:
    unpinned = [
        step["uses"]
        for job in _load(path)["jobs"].values()
        for step in job["steps"]
        if "uses" in step and not FULL_SHA.match(step["uses"])
    ]
    assert unpinned == []


@pytest.mark.parametrize("path", SCOPED, ids=lambda path: path.name)
def test_only_the_job_token_is_used_as_a_secret(path: Path) -> None:
    assert OTHER_SECRET.findall(path.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("path", SCOPED, ids=lambda path: path.name)
def test_no_step_is_allowed_to_fail_silently(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert "continue-on-error" not in text
    for script in _run_scripts(_load(path)):
        assert "|| true" not in script


def test_no_workflow_or_action_reaches_a_host() -> None:
    offenders = []
    for path in _all_yaml_files():
        text = path.read_text(encoding="utf-8")
        found = {m for script in _run_scripts(_load(path)) for m in HOST_COMMAND.findall(script)}
        found |= set(HOST_SECRET.findall(text))
        found |= {word for word in ("StrictHostKeyChecking", "ssh-keyscan") if word in text}
        if found:
            offenders.append((path.name, sorted(found)))
    assert offenders == []


def test_the_ssh_deploy_action_is_gone_and_nothing_calls_it() -> None:
    assert not (GITHUB / "actions" / "ssh-deploy").exists()
    callers = [path.name for path in _all_yaml_files() if "ssh-deploy" in path.read_text(encoding="utf-8")]
    assert callers == []


def test_no_job_binds_the_production_environment() -> None:
    bound = []
    for path in WORKFLOWS.glob("*.yml"):
        for job_id, job in _load(path)["jobs"].items():
            environment = job.get("environment")
            name = environment.get("name") if isinstance(environment, dict) else environment
            if name == "production":
                bound.append(f"{path.name}:{job_id}")
    assert bound == []


def test_publishing_is_manual_dispatch_with_one_boolean_input() -> None:
    doc, _, _ = _publish()
    triggers = _triggers(doc)
    assert set(triggers) == {"workflow_dispatch"}
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert {name: spec["type"] for name, spec in inputs.items()} == {"dry_run": "boolean"}
    assert inputs["dry_run"]["default"] is False


def test_a_ref_other_than_main_fails_the_run_instead_of_skipping_it() -> None:
    _, job, steps = _publish()
    assert "if" not in job
    first = steps[0]
    assert first["if"] == "github.ref != 'refs/heads/main' && inputs.dry_run != true"
    assert "exit 1" in first["run"]
    assert "uses" not in first


def test_permissions_are_the_minimum_for_publishing_and_attesting() -> None:
    doc, job, _ = _publish()
    assert doc["permissions"] == {"contents": "read"}
    assert job["permissions"] == PUBLISH_PERMISSIONS


def test_the_image_is_scanned_before_it_is_pushed_and_the_gate_is_unrelaxed() -> None:
    _, _, steps = _publish()
    build, scan, push = (_position(steps, name) for name in ("build", "scan", "push"))
    assert build < scan < push
    assert steps[build]["with"]["push"] is False
    assert steps[build]["with"]["load"] is True
    gate = steps[scan]["with"]
    assert gate["exit-code"] == "1"
    assert gate["severity"] == "HIGH,CRITICAL"
    assert gate["ignore-unfixed"] is True
    assert gate["image-ref"] == steps[build]["with"]["tags"]
    assert "if" not in steps[scan]
    assert "docker push" in steps[push]["run"]
    pushing = [step.get("id") for step in steps if "docker push" in str(step.get("run", ""))]
    assert pushing == ["push"]


def test_no_mutable_tag_is_published() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    assert ":latest" not in text
    _, _, steps = _publish()
    assert _step(steps, "build")["with"]["tags"] == "${{ steps.image.outputs.name }}:${{ github.sha }}"


def test_the_build_carries_the_commit_it_was_built_from() -> None:
    _, _, steps = _publish()
    build = _step(steps, "build")["with"]
    assert "GIT_SHA=${{ github.sha }}" in build["build-args"]
    assert "org.opencontainers.image.revision=${{ github.sha }}" in build["labels"]


def test_the_attestation_is_bound_to_the_pushed_digest() -> None:
    _, _, steps = _publish()
    push, attest, verify = (_position(steps, name) for name in ("push", "attest", "verify"))
    assert push < attest < verify
    action = steps[attest]
    assert action["uses"].startswith(ATTEST_ACTION + "@")
    assert FULL_SHA.match(action["uses"])
    bound = action["with"]
    assert bound["subject-digest"] == "${{ steps.push.outputs.digest }}"
    assert bound["subject-name"] == "${{ steps.image.outputs.name }}"
    assert bound["push-to-registry"] is True
    assert "path" not in "".join(bound)


def test_the_digest_must_be_a_sha256_of_this_image_or_the_push_step_fails() -> None:
    _, _, steps = _publish()
    script = _step(steps, "push")["run"]
    assert "set -euo pipefail" in script
    assert "sha256:[0-9a-f]{64}" in script
    assert "exit 1" in script
    assert 'echo "digest=' in script


def test_verification_pins_repo_workflow_ref_commit_and_the_digest() -> None:
    _, _, steps = _publish()
    verify = _step(steps, "verify")
    script = verify["run"]
    for required in (
        "gh attestation verify",
        "oci://${IMAGE_NAME}@${IMAGE_DIGEST}",
        '--repo "$GITHUB_REPOSITORY"',
        "/.github/workflows/deploy.yml",
        "--source-ref refs/heads/main",
        '--source-digest "$GITHUB_SHA"',
        "--deny-self-hosted-runners",
    ):
        assert required in script, required
    assert script.rstrip().endswith("exit 1")
    assert verify["env"]["IMAGE_DIGEST"] == "${{ steps.push.outputs.digest }}"


def test_only_the_attestation_and_its_verification_consume_the_pushed_digest() -> None:
    _, _, steps = _publish()
    consumers = [step.get("id") for step in steps if _mentions(step, "steps.push.outputs.digest")]
    assert consumers == ["attest", "verify"]
    later = steps[_position(steps, "verify") + 1 :]
    assert later
    for step in later:
        assert not _mentions(step, "steps.push.outputs"), step
        assert _mentions(step, "steps.verify.outputs.reference"), step


def test_dry_run_still_builds_and_scans_but_never_publishes() -> None:
    _, _, steps = _publish()
    guarded = {step.get("id") or step["name"] for step in steps if "inputs.dry_run" in str(step.get("if", ""))}
    assert {"push", "attest", "verify"} <= guarded
    login = [step for step in steps if str(step.get("uses", "")).startswith("docker/login-action@")]
    assert len(login) == 1
    assert "inputs.dry_run" in login[0]["if"]
    for step_id in ("image", "build", "scan"):
        assert "inputs.dry_run" not in str(_step(steps, step_id).get("if", ""))


def test_the_registry_login_happens_after_the_scan_and_before_the_push() -> None:
    _, _, steps = _publish()
    logins = [i for i, step in enumerate(steps) if str(step.get("uses", "")).startswith("docker/login-action@")]
    assert len(logins) == 1
    assert _position(steps, "scan") < logins[0] < _position(steps, "push")


def test_canary_workflow_only_evaluates_and_says_so() -> None:
    doc = _load(CANARY)
    assert "deploy" not in doc["name"].lower()
    assert _triggers(doc) == {"push": {"branches": ["main"]}}
    scripts = _run_scripts(doc)
    evaluate = [script for script in scripts if "auto_release_orchestrator.py" in script]
    assert len(evaluate) == 1
    assert "--dry-run" in evaluate[0]
    assert not any(job.get("environment") for job in doc["jobs"].values())


def test_docker_build_workflow_stays_build_only() -> None:
    doc = _load(DOCKER_BUILD)
    assert doc["permissions"] == {"contents": "read"}
    assert all("permissions" not in job for job in doc["jobs"].values())
    text = DOCKER_BUILD.read_text(encoding="utf-8")
    for forbidden in ("push: true", "docker push", "docker/login-action", "id-token", "attest"):
        assert forbidden not in text, forbidden
    assert set(_triggers(doc)) == {"pull_request", "workflow_dispatch"}
