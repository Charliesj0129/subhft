"""Hot-path profile guard: shadow/enforce without a Python R47 counterpart is refused at boot and in every profile."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml

from hft_platform.hotpath import assembly as asm
from hft_platform.hotpath.assembly import HotpathBootRefused
from hft_platform.hotpath.profile_guard import hotpath_profile_problems, r47_pairable_ids
from hft_platform.services.bootstrap import SystemBootstrapper

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts/check_hotpath_profiles.py"
R47 = ["R47_MAKER_TMF"]


def _runner(*ids: str) -> SimpleNamespace:
    return SimpleNamespace(strategies=[SimpleNamespace(strategy_id=i, contract_families=("TMF_R1",)) for i in ids])


@pytest.mark.parametrize("mode", ["shadow", "enforce"])
def test_active_hotpath_with_orders_disabled_is_refused(mode: str) -> None:
    problems = hotpath_profile_problems(hotpath_mode=mode, order_mode="disabled", strategy_ids=R47)
    assert any("HFT_ORDER_MODE=disabled" in p for p in problems)


@pytest.mark.parametrize("mode", ["shadow", "enforce"])
def test_active_hotpath_without_r47_is_refused(mode: str) -> None:
    problems = hotpath_profile_problems(hotpath_mode=mode, order_mode="live", strategy_ids=[])
    assert any("R47_MAKER_TMF" in p for p in problems)


@pytest.mark.parametrize(
    ("kwargs", "needle"),
    [
        ({"hotpath_mode": "enforce", "order_mode": "sim"}, "needs HFT_MODE=sim"),
        ({"hotpath_mode": "enforce", "order_mode": "sim", "hft_mode": "real"}, "needs HFT_MODE=sim"),
        ({"hotpath_mode": "enforce", "order_mode": "sim", "hft_mode": "live"}, "needs HFT_MODE=sim"),
        ({"hotpath_mode": "enforce", "order_mode": "live", "broker": "fubon"}, "shioaji"),
        ({"hotpath_mode": "shadow", "order_mode": "bogus"}, "'bogus'"),
        ({"hotpath_mode": "turbo", "order_mode": "sim"}, "'turbo'"),
    ],
)
def test_other_unrunnable_combinations_are_refused(kwargs: dict[str, Any], needle: str) -> None:
    problems = hotpath_profile_problems(strategy_ids=R47, **kwargs)
    assert any(needle in p for p in problems), problems


def test_enforce_refuses_a_registry_beyond_r47() -> None:
    problems = hotpath_profile_problems(hotpath_mode="enforce", order_mode="live", strategy_ids=[*R47, "OTHER"])
    assert any("exactly" in p for p in problems)


@pytest.mark.parametrize(
    ("mode", "orders"),
    [("off", "disabled"), ("off", "sim"), ("shadow", "sim"), ("shadow", "live"), ("enforce", "live")],
)
def test_runnable_combinations_pass(mode: str, orders: str) -> None:
    assert hotpath_profile_problems(hotpath_mode=mode, order_mode=orders, strategy_ids=R47) == []


def test_r47_without_contract_families_or_disabled_cannot_pair() -> None:
    entries = [
        {"id": "R47_MAKER_TMF", "enabled": True},
        {"id": "X", "enabled": False},
        {"id": "Y", "enabled": True},
    ]
    assert r47_pairable_ids(entries) == ["Y"]


def test_every_shipped_profile_passes_the_guard() -> None:
    run = subprocess.run([sys.executable, str(SCRIPT)], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stdout + run.stderr


def _fixture_repo(tmp_path: Path, mode: str, compose_order_mode: str) -> Path:
    (tmp_path / "config/live").mkdir(parents=True)
    hotpath = yaml.safe_load((ROOT / "config/live/hotpath.yaml").read_text())
    hotpath["mode"] = mode
    (tmp_path / "config/live/hotpath.yaml").write_text(yaml.safe_dump(hotpath))
    shutil.copy(ROOT / "config/live/strategies.yaml", tmp_path / "config/live/strategies.yaml")
    compose = {"services": {"hft-engine": {"environment": [f"HFT_ORDER_MODE={compose_order_mode}"]}}}
    (tmp_path / "docker-compose.yml").write_text(yaml.safe_dump(compose))
    return tmp_path


def _lint(root: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root), *extra], capture_output=True, text=True, timeout=60
    )


def test_lint_fails_on_shadow_with_orders_disabled_fixture(tmp_path: Path) -> None:
    run = _lint(_fixture_repo(tmp_path, "shadow", "disabled"))
    assert run.returncode == 1, run.stdout
    assert "docker-compose.yml:hft-engine" in run.stdout and "HFT_ORDER_MODE=disabled" in run.stdout


def test_lint_fails_on_shadow_when_operator_can_pick_disabled(tmp_path: Path) -> None:
    run = _lint(_fixture_repo(tmp_path, "shadow", "${HFT_ORDER_MODE:-sim}"))
    assert run.returncode == 1, run.stdout
    assert "HFT_ORDER_MODE=disabled" in run.stdout


def test_lint_passes_on_shadow_with_orders_pinned_to_sim(tmp_path: Path) -> None:
    run = _lint(_fixture_repo(tmp_path, "shadow", "sim"))
    assert run.returncode == 0, run.stdout


def test_lint_checks_a_deployment_env_file(tmp_path: Path) -> None:
    root = _fixture_repo(tmp_path, "off", "sim")
    env = tmp_path / "deploy.env"
    env.write_text("HFT_ORDER_MODE=disabled\nHFT_HOTPATH_MODE=shadow\n")
    bad = _lint(root, "--env-file", str(env))
    assert bad.returncode == 1 and "deployment environment" in bad.stdout
    env.write_text("HFT_ORDER_MODE=disabled\nHFT_HOTPATH_MODE=off\n")
    assert _lint(root, "--env-file", str(env)).returncode == 0


def test_bootstrap_refuses_shadow_with_orders_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_HOTPATH_MODE", "shadow")
    monkeypatch.setenv("HFT_MD_WORKERS", "0")
    monkeypatch.setenv("HFT_ORDER_MODE", "disabled")
    builder = MagicMock(side_effect=AssertionError("an unpaired hot path must not build"))
    with patch.object(asm, "build_hotpath_assembly", builder):
        with pytest.raises(HotpathBootRefused, match="HFT_ORDER_MODE=disabled"):
            SystemBootstrapper({})._wire_hotpath(_runner(*R47), MagicMock(), MagicMock(), MagicMock())
    builder.assert_not_called()


def test_bootstrap_refuses_shadow_without_r47_strategy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_HOTPATH_MODE", "shadow")
    monkeypatch.setenv("HFT_MD_WORKERS", "0")
    monkeypatch.setenv("HFT_ORDER_MODE", "sim")
    builder = MagicMock(side_effect=AssertionError("an unpaired hot path must not build"))
    with patch.object(asm, "build_hotpath_assembly", builder):
        with pytest.raises(HotpathBootRefused, match="R47_MAKER_TMF"):
            SystemBootstrapper({})._wire_hotpath(_runner("OTHER"), MagicMock(), MagicMock(), MagicMock())
    builder.assert_not_called()


def test_bootstrap_builds_shadow_when_r47_runs_with_orders_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_HOTPATH_MODE", "shadow")
    monkeypatch.setenv("HFT_MD_WORKERS", "0")
    monkeypatch.setenv("HFT_ORDER_MODE", "sim")
    sentinel = object()
    with patch.object(asm, "build_hotpath_assembly", MagicMock(return_value=sentinel)):
        result = SystemBootstrapper({})._wire_hotpath(_runner(*R47), MagicMock(), MagicMock(), MagicMock())
    assert result is sentinel


def test_bootstrap_with_hotpath_off_ignores_disabled_orders(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_HOTPATH_MODE", "off")
    monkeypatch.setenv("HFT_ORDER_MODE", "disabled")
    assert SystemBootstrapper({})._wire_hotpath(_runner(), MagicMock(), MagicMock(), MagicMock()) is None


@pytest.mark.parametrize("mode", ["shadow", "enforce"])
@pytest.mark.parametrize("workers", [1, 2, 4, 8])
def test_sharded_market_data_is_allowed_with_an_active_hotpath(mode: str, workers: int) -> None:
    problems = hotpath_profile_problems(
        hotpath_mode=mode, order_mode="live", strategy_ids=R47, md_workers=workers, broker="shioaji"
    )
    assert problems == []


def test_enforce_on_the_simulation_server_is_runnable() -> None:
    """2026-12-21: enforce could only be exercised with real money. sim orders plus HFT_MODE=sim keep the
    kernel's dispatch on Shioaji's simulation server, so that pairing is the one sim profile enforce accepts."""
    assert hotpath_profile_problems(hotpath_mode="enforce", order_mode="sim", strategy_ids=R47, hft_mode="sim") == []
