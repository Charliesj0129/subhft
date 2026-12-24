"""Residual coverage for alpha.discovery: constructors that fail, non-protocol instances and module-name anchoring."""

from __future__ import annotations

from pathlib import Path
from types import ModuleType

import pytest

from hft_platform.alpha.discovery import AlphaDiscoveryRegistry, _to_module_name
from hft_platform.contracts.alpha import AlphaManifest, AlphaStatus, AlphaTier


def _manifest(alpha_id: str) -> AlphaManifest:
    return AlphaManifest(
        alpha_id=alpha_id,
        hypothesis="h",
        formula="1",
        paper_refs=(),
        data_fields=(),
        complexity="O(1)",
        status=AlphaStatus.DRAFT,
        tier=AlphaTier.TIER_1,
    )


class _Alpha:
    manifest = _manifest("residual_alpha")

    def update(self, **tick_data: object) -> float:
        return 0.0

    def reset(self) -> None:
        return None

    def get_signal(self) -> float:
        return 0.0


class _NeedsArgument(_Alpha):
    def __init__(self, required: int) -> None:
        self.required = required


def _module(name: str, **members: object) -> ModuleType:
    module = ModuleType(name)
    for key, value in members.items():
        setattr(module, key, value)
    return module


def test_explicit_alpha_class_that_cannot_be_constructed_registers_nothing() -> None:
    registry = AlphaDiscoveryRegistry()
    module = _module("residual_explicit", ALPHA_CLASS=_NeedsArgument)
    assert registry._load_module_alphas(module) is False
    assert registry.list_alpha_ids() == []
    assert registry.errors == ()


def test_explicit_alpha_class_that_constructs_is_registered() -> None:
    registry = AlphaDiscoveryRegistry()
    module = _module("residual_explicit_ok", ALPHA_CLASS=_Alpha)
    assert registry._load_module_alphas(module) is True
    assert registry.list_alpha_ids() == ["residual_alpha"]


def test_scanned_instance_that_is_not_an_alpha_is_not_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = AlphaDiscoveryRegistry()

    class _Plain:
        pass

    _Plain.__module__ = "residual_scan"
    module = _module("residual_scan", _Plain=_Plain)
    monkeypatch.setattr(registry, "_try_construct", lambda cls: cls())
    assert registry._load_module_alphas(module) is False
    assert registry.list_alpha_ids() == []
    assert registry.errors == ()


def test_scanned_class_with_required_argument_is_skipped_while_a_valid_one_registers() -> None:
    registry = AlphaDiscoveryRegistry()

    class NeedsArgument(_NeedsArgument):
        pass

    class Alpha(_Alpha):
        pass

    NeedsArgument.__module__ = "residual_scan_mixed"
    Alpha.__module__ = "residual_scan_mixed"
    module = _module("residual_scan_mixed", NeedsArgument=NeedsArgument, Alpha=Alpha)
    assert registry._load_module_alphas(module) is True
    assert registry.list_alpha_ids() == ["residual_alpha"]


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (Path("/opt/elsewhere/alphas/foo/impl.py"), "opt.elsewhere.alphas.foo.impl"),
        (Path("/opt/elsewhere/research/alphas/foo/impl.py"), "research.alphas.foo.impl"),
        (Path("research/alphas/foo/impl.py"), "research.alphas.foo.impl"),
    ],
)
def test_module_name_outside_the_cwd_is_anchored_at_research_only_when_present(
    path: Path, expected: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    assert _to_module_name(path) == expected
