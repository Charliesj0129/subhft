"""Residual coverage for hft_platform.alpha.canary_scheduler: loop supervision and per-canary failure isolation."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from structlog.testing import capture_logs

from hft_platform.alpha import canary_scheduler
from hft_platform.alpha.canary import CanaryStatus
from hft_platform.alpha.canary_scheduler import CanaryAutoScheduler


def _run(coro: Coroutine[Any, Any, Any]) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _status(alpha_id: str, state: str, reason: str = "because") -> CanaryStatus:
    return CanaryStatus(alpha_id=alpha_id, current_weight=0.02, state=state, reason=reason, checks={})


class _StubMonitor:
    def __init__(self, canaries: list[dict[str, Any]], states: dict[str, str]) -> None:
        self.canaries = canaries
        self.states = states
        self.evaluated: list[tuple[str, dict[str, Any]]] = []
        self.applied: list[CanaryStatus] = []

    def load_active_canaries(self) -> list[dict[str, Any]]:
        return self.canaries

    def evaluate(self, alpha_id: str, live_metrics: dict[str, Any]) -> CanaryStatus:
        self.evaluated.append((alpha_id, live_metrics))
        return _status(alpha_id, self.states[alpha_id], reason=f"reason-{alpha_id}")

    def apply_decision(self, status: CanaryStatus) -> None:
        self.applied.append(status)


class _FakeTask:
    def __init__(self, *, cancelled: bool = False, exc: BaseException | None = None) -> None:
        self._cancelled = cancelled
        self._exc = exc
        self.exception_calls = 0

    def cancelled(self) -> bool:
        return self._cancelled

    def exception(self) -> BaseException | None:
        self.exception_calls += 1
        return self._exc


def test_task_done_callback_ignores_cancelled_task_without_reading_exception() -> None:
    task = _FakeTask(cancelled=True)

    with capture_logs() as logs:
        CanaryAutoScheduler._task_done_callback(task)

    assert task.exception_calls == 0
    assert logs == []


def test_task_done_callback_is_quiet_for_clean_exit() -> None:
    with capture_logs() as logs:
        CanaryAutoScheduler._task_done_callback(_FakeTask(exc=None))

    assert logs == []


def test_task_done_callback_logs_the_exception_that_killed_the_loop() -> None:
    with capture_logs() as logs:
        CanaryAutoScheduler._task_done_callback(_FakeTask(exc=KeyError("gone")))

    assert len(logs) == 1
    assert logs[0]["event"] == "canary_auto_scheduler_task_died"
    assert logs[0]["log_level"] == "error"
    assert logs[0]["exc_type"] == "KeyError"
    assert logs[0]["error"] == "'gone'"


def test_started_task_that_raises_is_reported_through_done_callback(monkeypatch: pytest.MonkeyPatch) -> None:
    scheduler = CanaryAutoScheduler(monitor=MagicMock(), interval_s=3600.0)

    async def explode() -> None:
        raise RuntimeError("loop crashed")

    monkeypatch.setattr(scheduler, "_run_loop", explode)

    async def scenario() -> None:
        scheduler.start()
        assert scheduler._task is not None
        await asyncio.gather(scheduler._task, return_exceptions=True)

    with capture_logs() as logs:
        _run(scenario())

    died = [e for e in logs if e["event"] == "canary_auto_scheduler_task_died"]
    assert [(e["exc_type"], e["error"]) for e in died] == [("RuntimeError", "loop crashed")]


def test_run_loop_keeps_evaluating_after_an_evaluation_error(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)
        if len(sleeps) == 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(
        canary_scheduler,
        "asyncio",
        SimpleNamespace(sleep=fake_sleep, ensure_future=asyncio.ensure_future, Task=asyncio.Task),
    )
    scheduler = CanaryAutoScheduler(monitor=MagicMock(), interval_s=42.0)
    calls: list[int] = []

    async def flaky_evaluate_all() -> list[CanaryStatus]:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("clickhouse unavailable")
        return []

    monkeypatch.setattr(scheduler, "evaluate_all", flaky_evaluate_all)

    with capture_logs() as logs:
        with pytest.raises(asyncio.CancelledError):
            _run(scheduler._run_loop())

    assert sleeps == [42.0, 42.0, 42.0]
    assert len(calls) == 2
    loop_errors = [e for e in logs if e["event"] == "canary_auto_evaluate_loop_error"]
    assert len(loop_errors) == 1
    assert loop_errors[0]["log_level"] == "error"


def test_evaluate_all_skips_canary_without_alpha_id_and_continues() -> None:
    monitor = _StubMonitor([{"weight": 0.02, "owner": "x"}, {"alpha_id": "a1"}], {"a1": "canary"})
    scheduler = CanaryAutoScheduler(monitor=monitor, interval_s=60.0, dry_run=True)

    with capture_logs() as logs:
        results = _run(scheduler.evaluate_all())

    assert [r.alpha_id for r in results] == ["a1"]
    assert [alpha for alpha, _ in monitor.evaluated] == ["a1"]
    skipped = [e for e in logs if e["event"] == "canary_auto_skip_no_id"]
    assert len(skipped) == 1
    assert skipped[0]["canary_keys"] == ["weight", "owner"]
    done = [e for e in logs if e["event"] == "canary_auto_evaluate_all_done"]
    assert (done[0]["total"], done[0]["evaluated"]) == (2, 1)


def test_evaluate_all_survives_notification_dispatch_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monitor = _StubMonitor(
        [{"alpha_id": "a1"}, {"alpha_id": "a2"}],
        {"a1": "rolled_back", "a2": "graduated"},
    )
    dispatcher = MagicMock()
    spawned: list[str] = []

    def refuse_to_spawn(coro: Any, *, name: str) -> None:
        spawned.append(name)
        raise RuntimeError("no running loop")

    monkeypatch.setattr(canary_scheduler, "spawn_retained", refuse_to_spawn)
    scheduler = CanaryAutoScheduler(
        monitor=monitor,
        interval_s=60.0,
        dry_run=False,
        notification_dispatcher=dispatcher,
    )

    with capture_logs() as logs:
        results = _run(scheduler.evaluate_all())

    assert [r.state for r in results] == ["rolled_back", "graduated"]
    assert [s.alpha_id for s in monitor.applied] == ["a1", "a2"]
    assert spawned == ["notify_canary_action", "notify_canary_action"]
    dispatcher.notify_canary_action.assert_any_call(alpha_id="a1", action="rolled_back", reason="reason-a1")
    dispatcher.notify_canary_action.assert_any_call(alpha_id="a2", action="graduated", reason="reason-a2")
    failures = [e for e in logs if e["event"] == "canary_auto_notify_failed"]
    assert [(e["alpha_id"], e["error"]) for e in failures] == [("a1", "no running loop"), ("a2", "no running loop")]
    assert not [e for e in logs if e["event"] == "canary_auto_evaluate_error"]


def test_evaluate_all_does_not_notify_for_holding_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monitor = _StubMonitor([{"alpha_id": "a1"}], {"a1": "canary"})
    dispatcher = MagicMock()
    spawned: list[Any] = []
    monkeypatch.setattr(canary_scheduler, "spawn_retained", lambda coro, *, name: spawned.append(name))
    scheduler = CanaryAutoScheduler(
        monitor=monitor,
        interval_s=60.0,
        dry_run=False,
        notification_dispatcher=dispatcher,
    )

    _run(scheduler.evaluate_all())

    assert [s.state for s in monitor.applied] == ["canary"]
    assert spawned == []
    dispatcher.notify_canary_action.assert_not_called()
