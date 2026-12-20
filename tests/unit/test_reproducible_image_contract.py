"""The image build keeps the inputs that make it reproducible: pinned base, pinned Debian snapshot, fixed timestamps."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = (ROOT / "Dockerfile").read_text(encoding="utf-8")
DOCKERIGNORE = (ROOT / ".dockerignore").read_text(encoding="utf-8")
MAKEFILE = (ROOT / "Makefile").read_text(encoding="utf-8")
DIGEST = r"@sha256:[0-9a-f]{64}"
SNAPSHOT_URI = re.compile(r"^URIs: http://snapshot\.debian\.org/archive/(debian|debian-security)/\d{8}T\d{6}Z/$")


def _stages() -> list[list[str]]:
    """Dockerfile instruction lines (continuations joined) grouped by FROM."""
    joined = re.sub(r"\s*\\\n\s*", " ", DOCKERFILE)
    stages: list[list[str]] = []
    for line in joined.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("FROM "):
            stages.append([])
        stages[-1].append(line)
    return stages


def test_syntax_frontend_is_pinned_by_digest():
    assert re.match(rf"# syntax=docker/dockerfile:\d+\.\d+{DIGEST}$", DOCKERFILE.splitlines()[0])


def test_every_stage_starts_from_the_same_digest_pinned_python_base():
    bases = {stage[0].split()[1] for stage in _stages()}
    assert len(_stages()) == 2
    assert len(bases) == 1
    assert re.fullmatch(rf"python:3\.12-slim-bookworm{DIGEST}", bases.pop())


def test_debian_sources_use_only_pinned_snapshot_archives():
    SOURCES = (ROOT / "docker" / "build" / "debian.sources").read_text(encoding="utf-8")
    uris = [line for line in SOURCES.splitlines() if line.startswith("URIs:")]
    assert len(uris) == 2
    assert all(SNAPSHOT_URI.match(line) for line in uris)
    assert "deb.debian.org" not in SOURCES and "security.debian.org" not in SOURCES
    assert SOURCES.count("Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg") == 2
    assert SOURCES.count("Check-Valid-Until: no") == 2


def test_apt_runs_only_after_the_snapshot_sources_are_installed():
    runtime = _stages()[1]
    copy = next(i for i, line in enumerate(runtime) if "docker/build/debian.sources" in line)
    assert "/etc/apt/sources.list.d/debian.sources" in runtime[copy]
    apt = [i for i, line in enumerate(runtime) if "apt-get" in line]
    assert apt and min(apt) > copy


def test_apt_step_upgrades_installs_and_leaves_no_timestamped_logs():
    step = next(line for line in _stages()[1] if "apt-get" in line)
    assert " upgrade " in step and " install " in step
    for leftover in (
        "/var/lib/apt/lists",
        "/var/log/apt",
        "/var/log/dpkg.log",
        "/var/log/alternatives.log",
        "/var/cache/ldconfig/aux-cache",
    ):
        assert leftover in step


@pytest.mark.parametrize(
    ("stage", "command"),
    [(0, "hatchling build"), (1, "pip install --no-cache-dir --timeout 600 --retries 10 --require-hashes")],
)
def test_source_date_epoch_reaches_the_step_that_writes_timestamps(stage, command):
    lines = _stages()[stage]
    declared = next(i for i, line in enumerate(lines) if line == "ARG SOURCE_DATE_EPOCH")
    used = next(i for i, line in enumerate(lines) if command in line)
    assert declared < used


def test_build_identity_arguments_are_unchanged():
    runtime = "\n".join(_stages()[1])
    for expected in (
        "ARG GIT_SHA=unknown",
        "ARG BUILD_TS=unknown",
        "ENV HFT_GIT_SHA=${GIT_SHA} HFT_BUILD_TS=${BUILD_TS}",
    ):
        assert expected in runtime


def _docker_pattern(pattern: str) -> re.Pattern[str]:
    """A .dockerignore pattern as Docker reads it: relative to the context root, `**` crosses directories."""
    body, index = "", 0
    pattern = pattern.rstrip("/")
    while index < len(pattern):
        if pattern.startswith("**/", index):
            body, index = body + "(?:.*/)?", index + 3
        elif pattern.startswith("**", index):
            body, index = body + ".*", index + 2
        elif pattern[index] == "*":
            body, index = body + "[^/]*", index + 1
        elif pattern[index] == "?":
            body, index = body + "[^/]", index + 1
        else:
            body, index = body + re.escape(pattern[index]), index + 1
    return re.compile(f"^{body}$")


def _excluded(path: str, patterns: list[str]) -> bool:
    parts = path.split("/")
    parents = ["/".join(parts[: i + 1]) for i in range(len(parts))]
    verdict = False
    for raw in patterns:
        negated = raw.startswith("!")
        regex = _docker_pattern(raw.lstrip("!"))
        if any(regex.match(parent) for parent in parents):
            verdict = not negated
    return verdict


DOCKERIGNORE_PATTERNS = [ln.strip() for ln in DOCKERIGNORE.splitlines() if ln.strip() and not ln.startswith("#")]


@pytest.mark.parametrize(
    "path",
    [
        "src/hft_platform/__pycache__/main.cpython-312.pyc",
        "src/hft_platform/risk/__pycache__",
        "scripts/__pycache__/helper.cpython-312.pyc",
        "config/stale.pyc",
        "src/hft_platform/old.pyo",
        "src/hft_platform.egg-info/PKG-INFO",
        "src/hft_platform/.mypy_cache/3.12/meta.json",
    ],
)
def test_dockerignore_keeps_nested_bytecode_and_tool_caches_out_of_the_context(path):
    assert _excluded(path, DOCKERIGNORE_PATTERNS)


@pytest.mark.parametrize(
    "path",
    [
        "src/hft_platform/__init__.py",
        "docker/build/debian.sources",
        "docker/build/requirements.txt",
        "scripts/test_deployment_image.sh",
        "config/base/main.yaml",
        "pyproject.toml",
        "uv.lock",
    ],
)
def test_dockerignore_still_sends_what_the_dockerfile_copies(path):
    assert not _excluded(path, DOCKERIGNORE_PATTERNS)


def test_make_target_runs_the_verification_script():
    assert re.search(r"^\.PHONY: verify-reproducible-build$", MAKEFILE, re.MULTILINE)
    recipe = re.search(r"^verify-reproducible-build:.*\n((?:\t.*\n)+)", MAKEFILE, re.MULTILINE)
    assert recipe is not None
    assert "scripts/verify_reproducible_build.py" in recipe.group(1)
