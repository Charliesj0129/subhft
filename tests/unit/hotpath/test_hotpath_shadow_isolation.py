"""Shadow mode is a pure observer: it never binds recovery, never escalates and never raises into legacy callers."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from hft_platform import events
from hft_platform.hotpath.assembly import MODE_ENFORCE, MODE_SHADOW
from hft_platform.services import system as system_module
from tests.unit.hotpath.test_hotpath_assembly import Calls, _fake_assembly
from tests.unit.test_auto_recovery_wiring import _boot_system

pytestmark = [pytest.mark.usefixtures("compiled_kernels"), pytest.mark.timeout(func_only=True)]

HOOKS = (
    "before_event",
    "after_strategy",
    "on_strategy_skipped",
    "after_event",
    "on_risk_feedback",
    "on_fill_applied",
    "on_order_terminal",
)


class _Recovery:
    armed = True

    def __init__(self) -> None:
        self.calls: list[str] = []

    def escalate(self, reason: str) -> bool:
        self.calls.append(reason)
        return True


class _Lob:
    symbol = "TMFL6"


class _Gap:
    pass


def _boom(*_args: Any, **_kwargs: Any) -> None:
    raise RuntimeError("boom")


def _rig(tmp_path: Any, mode: str) -> Any:
    assembly, _ = _fake_assembly(tmp_path, Calls(), mode)
    assembly.config = replace(assembly.config, drive="inline")
    assembly.request_symbols(("TMFL6",))
    assembly.reconcile()
    assembly.stack.engine.drain = lambda *_a, **_k: 0
    assembly.strategy._ttl_released_keys = set()
    return assembly


async def _settle(assembly: Any) -> None:
    for _ in range(3):
        await asyncio.sleep(0)
    task = assembly._shadow_task
    if task is not None:
        await task


def _patch_clock(assembly: Any) -> list[float]:
    clock = [0.0]
    assembly._shadow_clock = lambda: clock[0]
    return clock


def _patch_prepare(assembly: Any, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    prepared: list[int] = []

    async def prepare() -> bool:
        prepared.append(assembly.arm_generation)
        assembly._mismatch_pending = False
        return True

    monkeypatch.setattr(assembly, "prepare_recovery", prepare)
    return prepared


def test_shadow_binding_is_refused_and_enforce_binding_is_made(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HFT_AUTO_RECOVERY_ENABLED", raising=False)
    shadow, _ = _fake_assembly(tmp_path / "s", Calls(), MODE_SHADOW)
    system = _boot_system()
    system.hotpath_assembly = shadow
    assert system_module._engage_auto_recovery(system, "live") is True
    assert system.auto_recovery._hotpath is None
    assert shadow.recovery is None

    enforce, _ = _fake_assembly(tmp_path / "e", Calls(), MODE_ENFORCE)
    system = _boot_system()
    system.hotpath_assembly = enforce
    assert system_module._engage_auto_recovery(system, "live") is True
    assert system.auto_recovery._hotpath is enforce
    assert enforce.recovery is system.auto_recovery


def test_shadow_lockstep_mismatch_never_escalates_and_reseeds_once_per_window(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def main() -> None:
        assembly = _rig(tmp_path, MODE_SHADOW)
        recovery = _Recovery()
        assembly.bind_recovery(recovery)
        clock = _patch_clock(assembly)
        prepared = _patch_prepare(assembly, monkeypatch)
        assembly._loop = asyncio.get_running_loop()

        assembly._mismatch("first")
        await _settle(assembly)
        assert len(prepared) == 1
        assert assembly.shadow_reseeds == 1
        assert recovery.calls == []

        assembly._mismatch("second")
        await _settle(assembly)
        assert len(prepared) == 1
        assert assembly._mismatch_pending is True

        clock[0] = 4.9
        assembly._recover_mismatch("pending_reseed")
        await _settle(assembly)
        assert len(prepared) == 1

        clock[0] = 5.0
        assembly._recover_mismatch("pending_reseed")
        await _settle(assembly)
        assert len(prepared) == 2
        assert assembly.shadow_reseeds == 2
        assert assembly.shadow_reseed_failures == 0
        assert recovery.calls == []

    asyncio.run(main())


def test_shadow_failed_reseed_is_counted_and_stays_pending(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    async def main() -> None:
        assembly = _rig(tmp_path, MODE_SHADOW)
        _patch_clock(assembly)

        async def refuse() -> bool:
            return False

        monkeypatch.setattr(assembly, "prepare_recovery", refuse)
        assembly._loop = asyncio.get_running_loop()
        assembly._mismatch("first")
        await _settle(assembly)
        assert assembly.shadow_reseeds == 1
        assert assembly.shadow_reseed_failures == 1
        assert assembly._mismatch_pending is True

    asyncio.run(main())


def test_enforce_lockstep_mismatch_still_escalates_once(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    async def main() -> None:
        assembly = _rig(tmp_path, MODE_ENFORCE)
        recovery = _Recovery()
        assembly.bind_recovery(recovery)
        prepared = _patch_prepare(assembly, monkeypatch)
        assembly._loop = asyncio.get_running_loop()
        assembly._mismatch("x")
        await _settle(assembly)
        assert recovery.calls == ["hotpath_lockstep:x"]
        assert prepared == []

    asyncio.run(main())


def test_shadow_stack_rebuild_never_escalates(tmp_path: Any) -> None:
    async def main() -> None:
        assembly = _rig(tmp_path, MODE_SHADOW)
        recovery = _Recovery()
        assembly.bind_recovery(recovery)
        assembly._loop = asyncio.get_running_loop()
        assembly._build_stack(("TMFL6",))
        await _settle(assembly)
        assert assembly.builds == 2
        assert recovery.calls == []

    asyncio.run(main())


def test_enforce_stack_rebuild_still_escalates(tmp_path: Any) -> None:
    async def main() -> None:
        assembly = _rig(tmp_path, MODE_ENFORCE)
        recovery = _Recovery()
        assembly.bind_recovery(recovery)
        assembly._loop = asyncio.get_running_loop()
        assembly._build_stack(("TMFL6",))
        await _settle(assembly)
        assert recovery.calls == ["hotpath_stack_rebuilt"]

    asyncio.run(main())


def _invoke(hook: str, assembly: Any) -> Any:
    strategy_id = assembly.strategy_id
    if hook == "before_event":
        return assembly.before_event(object())
    if hook == "after_strategy":
        return assembly.after_strategy(assembly.strategy, _Lob(), (), ())
    if hook == "on_strategy_skipped":
        return assembly.on_strategy_skipped(assembly.strategy)
    if hook == "after_event":
        return assembly.after_event(_Gap())
    if hook == "on_risk_feedback":
        feedback = SimpleNamespace(strategy_id=strategy_id, symbol="TMFL6", was_approved=True, side=None)
        return assembly.on_risk_feedback(feedback)
    if hook == "on_fill_applied":
        fill = SimpleNamespace(strategy_id=strategy_id, order_id="o1", qty=1, side=1, symbol="TMFL6")
        return assembly.on_fill_applied(fill)
    terminal = SimpleNamespace(
        strategy_id=strategy_id,
        status=3,
        order_id="o2",
        side=1,
        symbol="TMFL6",
        remaining_qty=0,
        client_order_id="c",
    )
    return assembly.on_order_terminal(terminal, 0)


def _break_hook(hook: str, assembly: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    if hook == "before_event":
        assembly._mismatch_pending = True
        monkeypatch.setattr(assembly, "_recover_mismatch", _boom)
    elif hook == "after_strategy":
        monkeypatch.setattr(assembly, "_lockstep_key", lambda _stack, _event: 1)
        monkeypatch.setattr(assembly, "_intent_decisions", _boom)
        monkeypatch.setattr(assembly.stack, "comparator", SimpleNamespace(expected=_boom, ready=True))
    elif hook == "on_strategy_skipped":
        monkeypatch.setattr(assembly, "policy_blocked", _boom)
    else:
        monkeypatch.setattr(assembly, "_feedback", _boom)


@pytest.fixture
def hook_events(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(events, "LOBStatsEvent", _Lob)
    monkeypatch.setattr(events, "GapEvent", _Gap)


NEUTRAL = {"after_strategy": False}


@pytest.mark.parametrize("hook", HOOKS)
def test_shadow_hook_failure_is_contained_and_disarms(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, hook_events: None, hook: str
) -> None:
    async def main() -> None:
        assembly = _rig(tmp_path, MODE_SHADOW)
        _patch_clock(assembly)
        _patch_prepare(assembly, monkeypatch)
        _break_hook(hook, assembly, monkeypatch)
        generation = assembly.arm_generation
        result = _invoke(hook, assembly)
        await _settle(assembly)
        assert result == NEUTRAL.get(hook)
        assert assembly.shadow_hook_errors == 1
        assert assembly.arm_generation > generation
        assert assembly._mismatch_pending is True

    asyncio.run(main())


@pytest.mark.parametrize("hook", HOOKS)
def test_enforce_hook_failure_still_propagates(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, hook_events: None, hook: str
) -> None:
    async def main() -> None:
        assembly = _rig(tmp_path, MODE_ENFORCE)
        _break_hook(hook, assembly, monkeypatch)
        with pytest.raises(RuntimeError, match="boom"):
            _invoke(hook, assembly)
        assert assembly.shadow_hook_errors == 0

    asyncio.run(main())
