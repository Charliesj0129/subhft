"""The base compose file and the production overlay render, alone and together."""

from __future__ import annotations

import shutil
from collections.abc import Callable
from typing import Any

import pytest

pytestmark = pytest.mark.skipif(shutil.which("docker") is None, reason="docker CLI not available")

Renderer = Callable[..., dict[str, Any]]


def test_base_compose_runs_the_platform_module(compose_render: Renderer) -> None:
    command = compose_render("docker-compose.yml")["services"]["hft-engine"]["command"]

    assert "python -m hft_platform.main" in " ".join(command)


def test_production_overlay_hardens_the_engine_and_binds_ports_to_loopback(compose_render: Renderer) -> None:
    services = compose_render("docker-compose.yml", "docker-compose.production.yml")["services"]

    assert services["hft-engine"]["read_only"] is True
    assert "no-new-privileges:true" in services["hft-engine"]["security_opt"]
    assert "127.0.0.1" in {port.get("host_ip") for port in services["clickhouse"]["ports"]}
