"""Coverage tests for the front_month_watch run loop: env interval, default metrics, failure survival."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from hft_platform.ops import front_month_watch as fmw


class _StopLoop(Exception):
    pass


def _install_sleep(monkeypatch: pytest.MonkeyPatch, stop_after: int) -> list[float]:
    """Replace the loop's asyncio handle so sleep records its delay and ends the loop."""
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)
        if len(delays) >= stop_after:
            raise _StopLoop

    monkeypatch.setattr(fmw, "asyncio", SimpleNamespace(to_thread=asyncio.to_thread, sleep=fake_sleep))
    return delays


def _report(root: str = "TMF", *, subscribed: bool = True, off_front: tuple = ()) -> fmw.FrontMonthReport:
    return fmw.FrontMonthReport(
        root=root,
        expected=f"{root}L6",
        subscribed=subscribed,
        strategies_on_front={"S": not off_front},
        off_front=off_front,
    )


def _metrics() -> SimpleNamespace:
    def _gauge() -> MagicMock:
        gauge = MagicMock()
        gauge.labels.return_value = gauge
        return gauge

    return SimpleNamespace(
        front_month_subscribed=_gauge(),
        front_month_strategy_on_front=_gauge(),
        front_month_check_timestamp_seconds=MagicMock(),
    )


@pytest.mark.asyncio
async def test_interval_comes_from_env_and_default_metrics_getter_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    import hft_platform.observability.metrics as metrics_module

    metrics = _metrics()
    getter_calls: list[int] = []

    def fake_get_metrics() -> SimpleNamespace:
        getter_calls.append(1)
        return metrics

    monkeypatch.setattr(metrics_module, "get_metrics", fake_get_metrics)
    monkeypatch.setenv("HFT_FRONT_MONTH_WATCH_S", "15")
    monkeypatch.setattr(fmw.timebase, "now_ns", lambda: 2_000_000_000)
    monkeypatch.setattr(fmw, "evaluate_front_month", lambda *_a, **_k: [_report()])
    delays = _install_sleep(monkeypatch, stop_after=1)
    runner = SimpleNamespace(strategies=[SimpleNamespace(strategy_id="S", symbols=["TMFL6"])])
    feed = SimpleNamespace(subscribed_codes={"TMFL6"})

    with pytest.raises(_StopLoop):
        await fmw.run_front_month_watch(runner, feed)

    assert delays == [15.0]
    assert getter_calls == [1]
    metrics.front_month_subscribed.labels.assert_called_once_with(root="TMF")
    metrics.front_month_subscribed.set.assert_called_once_with(1)
    metrics.front_month_check_timestamp_seconds.set.assert_called_once_with(2.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["0", "-5"])
async def test_non_positive_env_interval_disables_the_watch(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("HFT_FRONT_MONTH_WATCH_S", raw)
    getter = MagicMock()
    delays = _install_sleep(monkeypatch, stop_after=1)

    result = await fmw.run_front_month_watch(SimpleNamespace(), SimpleNamespace(), metrics_getter=getter)

    assert result is None
    assert delays == []
    getter.assert_not_called()


@pytest.mark.asyncio
async def test_unset_env_uses_the_default_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HFT_FRONT_MONTH_WATCH_S", raising=False)
    monkeypatch.setattr(fmw, "evaluate_front_month", lambda *_a, **_k: [])
    delays = _install_sleep(monkeypatch, stop_after=1)

    with pytest.raises(_StopLoop):
        await fmw.run_front_month_watch(SimpleNamespace(strategies=[]), SimpleNamespace(), metrics_getter=lambda: None)

    assert delays == [fmw.DEFAULT_INTERVAL_S]


@pytest.mark.asyncio
async def test_one_failing_cycle_is_logged_and_the_next_cycle_still_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    logger = MagicMock()
    monkeypatch.setattr(fmw, "logger", logger)
    monkeypatch.setattr(fmw.timebase, "now_ns", lambda: 1_000_000_000)
    outcomes: list[Any] = [RuntimeError("calendar unavailable"), [_report()]]

    def fake_evaluate(*_a: Any, **_k: Any) -> list[fmw.FrontMonthReport]:
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(fmw, "evaluate_front_month", fake_evaluate)
    metrics = _metrics()
    delays = _install_sleep(monkeypatch, stop_after=2)

    with pytest.raises(_StopLoop):
        await fmw.run_front_month_watch(
            SimpleNamespace(strategies=[]), SimpleNamespace(), metrics_getter=lambda: metrics, interval_s=7
        )

    assert delays == [7, 7]
    logger.warning.assert_called_once_with("front_month_watch_failed", error="calendar unavailable")
    metrics.front_month_subscribed.set.assert_called_once_with(1)
    logger.info.assert_called_once_with("front_month_ok", root="TMF", expected="TMFL6")


@pytest.mark.asyncio
async def test_state_change_is_logged_once_not_every_cycle(monkeypatch: pytest.MonkeyPatch) -> None:
    logger = MagicMock()
    monkeypatch.setattr(fmw, "logger", logger)
    monkeypatch.setattr(fmw.timebase, "now_ns", lambda: 1_000_000_000)
    bad = _report(subscribed=False, off_front=(("S", "TMFK6"),))
    monkeypatch.setattr(fmw, "evaluate_front_month", lambda *_a, **_k: [bad])
    delays = _install_sleep(monkeypatch, stop_after=3)

    with pytest.raises(_StopLoop):
        await fmw.run_front_month_watch(
            SimpleNamespace(strategies=[]), SimpleNamespace(), metrics_getter=lambda: _metrics(), interval_s=1
        )

    assert len(delays) == 3
    logger.error.assert_called_once_with(
        "front_month_mismatch", root="TMF", expected="TMFL6", subscribed=False, off_front=["S:TMFK6"]
    )
