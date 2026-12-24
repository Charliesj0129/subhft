"""Shared staging for the production-compose integration tests.

Compose loads ``env_file`` (``required: true``) when it renders, so rendering inside
the repo would read the operator's real ``.env``: absent on CI, and a secret leak the
moment an assertion prints a value. Every render happens in a scratch directory holding
copies of the compose files, a placeholder ``.env``, and an environment carrying no
platform variables at all.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

_REPO_ROOT = Path(__file__).parent.parent.parent
_COMPOSE_FILES = (
    _REPO_ROOT / "docker-compose.yml",
    _REPO_ROOT / "docker-compose.production.yml",
)

# ``${VAR:?message}`` -- Compose aborts when one of these is unset.
_REQUIRED_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*):\?")

# The docker CLI needs these to find the daemon and its config. Nothing else is
# inherited, so no ``SHIOAJI_*`` / ``HFT_*`` / password value can reach either
# render -- and therefore none can reach an assertion message.
_DOCKER_ENV_KEYS = frozenset({"PATH", "HOME", "USER", "XDG_RUNTIME_DIR", "TMPDIR"})

_PLACEHOLDER = "placeholder-for-compose-tests"


def _docker_env(required: set[str]) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key in _DOCKER_ENV_KEYS or key.startswith("DOCKER_")}
    env.update({name: _PLACEHOLDER for name in required})
    return env


@pytest.fixture(scope="session")
def compose_render(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Callable[..., dict[str, Any]]]:
    """Render compose files by name from a scratch copy, parsed and cached.

    Call as ``compose_render("docker-compose.yml")`` or with several
    names to overlay them in order.
    """
    root = tmp_path_factory.mktemp("compose-staging")
    required: set[str] = set()
    for source in _COMPOSE_FILES:
        shutil.copy2(source, root / source.name)
        required |= set(_REQUIRED_VAR.findall(source.read_text(encoding="utf-8")))
    (root / ".env").write_text("# placeholder; the operator's real .env is never read by tests\n", encoding="utf-8")

    env = _docker_env(required)
    cache: dict[tuple[str, ...], dict[str, Any]] = {}

    def render(*names: str) -> dict[str, Any]:
        key = tuple(names)
        if key in cache:
            return cache[key]
        cmd = ["docker", "compose"]
        for name in key:
            cmd += ["-f", name]
        cmd += ["config"]
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=120,
            cwd=str(root),
            env=env,
            check=False,
        )
        if result.returncode != 0:
            errors = "\n".join(line for line in result.stderr.splitlines() if "level=warning" not in line)
            pytest.fail(f"docker compose config failed for {' + '.join(key)} (rc={result.returncode}):\n{errors}")
        cache[key] = yaml.safe_load(result.stdout)
        return cache[key]

    yield render
