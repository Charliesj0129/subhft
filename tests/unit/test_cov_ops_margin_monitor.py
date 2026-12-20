"""Coverage tests for hft_platform.ops.margin_monitor state transitions and broker shapes."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from hft_platform.ops import margin_monitor
from hft_platform.ops.margin_monitor import MarginCheckResult, MarginMonitor

STEP_NS = 1_000_000_000


class _Broker:
    def __init__(self, *responses: Any) -> None:
        self._responses = list(responses)
        self.calls = 0

    def get_margin(self) -> Any:
        self.calls += 1
        response = self._responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


@pytest.fixture
def fake_logger(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    logger = MagicMock()
    monkeypatch.setattr(margin_monitor, "logger", logger)
    return logger


def _events(method: MagicMock) -> list[str]:
    return [call.args[0] for call in method.call_args_list]


def _monitor(*responses: Any) -> MarginMonitor:
    return MarginMonitor(_Broker(*responses), warn_ratio=0.80, critical_ratio=0.90, poll_interval_s=1)


@pytest.mark.asyncio
async def test_attribute_style_margin_response_is_classified(fake_logger: MagicMock) -> None:
    monitor = _monitor(SimpleNamespace(margin_used=950, margin_available=1000))

    result = await monitor.check(STEP_NS)

    assert result == MarginCheckResult(ratio=0.95, action="critical", margin_used=950, margin_available=1000)


@pytest.mark.asyncio
async def test_attribute_style_response_without_fields_reads_as_zero_use(fake_logger: MagicMock) -> None:
    monitor = _monitor(SimpleNamespace())

    result = await monitor.check(STEP_NS)

    assert result == MarginCheckResult(ratio=0.0, action="ok", margin_used=0, margin_available=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("raw_available", [0, -500])
async def test_non_positive_available_margin_is_clamped_to_one_and_fails_toward_critical(
    fake_logger: MagicMock, raw_available: int
) -> None:
    monitor = _monitor(SimpleNamespace(margin_used=50, margin_available=raw_available))

    result = await monitor.check(STEP_NS)

    assert result.margin_available == 1
    assert result.margin_used == 50
    assert result.action == "critical"
    fake_logger.warning.assert_called_once_with(
        "margin_monitor.zero_or_negative_available", raw_available=raw_available, used=50
    )


@pytest.mark.asyncio
async def test_dict_response_with_negative_available_is_also_clamped(fake_logger: MagicMock) -> None:
    monitor = _monitor({"margin_used": 10, "margin_available": -3})

    result = await monitor.check(STEP_NS)

    assert (result.margin_used, result.margin_available, result.action) == (10, 1, "critical")
    assert _events(fake_logger.warning) == ["margin_monitor.zero_or_negative_available"]


@pytest.mark.asyncio
async def test_poll_before_interval_returns_none_without_calling_the_broker(fake_logger: MagicMock) -> None:
    broker = _Broker({"margin_used": 1, "margin_available": 10})
    monitor = MarginMonitor(broker, poll_interval_s=1)

    assert await monitor.check(STEP_NS // 2) is None
    assert broker.calls == 0


@pytest.mark.asyncio
async def test_broker_failure_returns_error_result_and_logs(fake_logger: MagicMock) -> None:
    monitor = _monitor(RuntimeError("api down"))

    result = await monitor.check(STEP_NS)

    assert result == MarginCheckResult(ratio=0.0, action="error", margin_used=0, margin_available=0)
    fake_logger.warning.assert_called_once_with("margin_monitor.poll_failed", error="api down")


@pytest.mark.asyncio
async def test_staying_critical_logs_the_error_only_once(fake_logger: MagicMock) -> None:
    critical = {"margin_used": 95, "margin_available": 100}
    monitor = _monitor(critical, critical, critical)

    actions = [(await monitor.check(STEP_NS * n)).action for n in (1, 2, 3)]

    assert actions == ["critical", "critical", "critical"]
    assert _events(fake_logger.error) == ["margin_monitor.critical"]


@pytest.mark.asyncio
async def test_staying_in_warning_logs_once_and_recovery_logs_once(fake_logger: MagicMock) -> None:
    warn = {"margin_used": 85, "margin_available": 100}
    ok = {"margin_used": 10, "margin_available": 100}
    monitor = _monitor(warn, warn, ok, ok)

    actions = [(await monitor.check(STEP_NS * n)).action for n in (1, 2, 3, 4)]

    assert actions == ["warn", "warn", "ok", "ok"]
    assert _events(fake_logger.warning) == ["margin_monitor.warning"]
    assert _events(fake_logger.info) == ["margin_monitor.recovered"]


@pytest.mark.asyncio
async def test_dropping_from_critical_to_warn_rearms_the_critical_log(fake_logger: MagicMock) -> None:
    critical = {"margin_used": 95, "margin_available": 100}
    warn = {"margin_used": 85, "margin_available": 100}
    monitor = _monitor(critical, warn, critical)

    actions = [(await monitor.check(STEP_NS * n)).action for n in (1, 2, 3)]

    assert actions == ["critical", "warn", "critical"]
    assert _events(fake_logger.error) == ["margin_monitor.critical", "margin_monitor.critical"]
    assert _events(fake_logger.warning) == []


@pytest.mark.asyncio
async def test_ratio_exactly_at_thresholds_classifies_upward(fake_logger: MagicMock) -> None:
    monitor = _monitor({"margin_used": 80, "margin_available": 100}, {"margin_used": 90, "margin_available": 100})

    first = await monitor.check(STEP_NS)
    second = await monitor.check(STEP_NS * 2)

    assert (first.action, second.action) == ("warn", "critical")
