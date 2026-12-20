"""Coverage tests for hft_platform.ops.platform_inputs probe fallbacks and fail-safe readers."""

from __future__ import annotations

import io
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from prometheus_client import CollectorRegistry, Gauge

from hft_platform.ops import platform_inputs as pi


class _Queue:
    def qsize(self) -> int:
        return 0


def _inputs(**overrides: Any) -> pi.PlatformDegradeInputs:
    q = _Queue()
    kwargs: dict[str, Any] = {
        "md_service": SimpleNamespace(),
        "recorder": SimpleNamespace(),
        "raw_queue": q,
        "raw_exec_queue": q,
        "recorder_queue": q,
        "risk_queue": q,
        "order_queue": q,
    }
    kwargs.update(overrides)
    return pi.PlatformDegradeInputs(**kwargs)


def _wal_gauge(value: float) -> SimpleNamespace:
    registry = CollectorRegistry()
    gauge = Gauge("wal_backlog_files", "wal backlog", registry=registry)
    gauge.set(value)
    return SimpleNamespace(wal_backlog_files=gauge)


@pytest.fixture(autouse=True)
def reset_calendar_fault(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pi, "_calendar_fault_seen", None)


def test_calendar_counter_failure_is_logged_at_debug_and_the_fault_is_still_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hft_platform.observability.metrics as metrics_module

    logger = MagicMock()
    monkeypatch.setattr(pi, "logger", logger)

    class _BrokenRegistry:
        @staticmethod
        def get() -> Any:
            raise RuntimeError("registry boom")

    monkeypatch.setattr(metrics_module, "MetricsRegistry", _BrokenRegistry)

    pi._note_calendar_unavailable(ValueError("calendar down"))

    logger.debug.assert_called_once_with("platform_inputs_calendar_counter_failed", error="registry boom")
    assert logger.warning.call_args.args == ("platform_inputs_calendar_unavailable",)
    assert logger.warning.call_args.kwargs["error"] == "ValueError: calendar down"


def test_repeated_identical_calendar_fault_is_only_warned_once(monkeypatch: pytest.MonkeyPatch) -> None:
    import hft_platform.observability.metrics as metrics_module

    counter = MagicMock()
    monkeypatch.setattr(metrics_module.MetricsRegistry, "get", staticmethod(lambda: counter))
    logger = MagicMock()
    monkeypatch.setattr(pi, "logger", logger)

    pi._note_calendar_unavailable(ValueError("same"))
    pi._note_calendar_unavailable(ValueError("same"))

    assert counter.platform_inputs_calendar_unavailable_total.inc.call_count == 2
    assert logger.warning.call_count == 1
    logger.debug.assert_called_once_with("platform_inputs_calendar_unavailable", error="ValueError: same")


def _patch_status(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    monkeypatch.setattr(pi, "open", lambda *_a, **_k: io.StringIO(text), raising=False)


def test_read_rss_bytes_converts_kib_to_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_status(monkeypatch, "Name:\tpython\nVmRSS:\t   2048 kB\nThreads:\t3\n")

    assert pi._read_rss_bytes() == 2048 * 1024


@pytest.mark.parametrize("text", ["Name:\tpython\nThreads:\t3\n", "", "VmRSS:\nThreads:\t3\n"])
def test_read_rss_bytes_is_zero_when_no_usable_vmrss_line(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    _patch_status(monkeypatch, text)

    assert pi._read_rss_bytes() == 0


def test_read_rss_bytes_is_zero_when_status_file_is_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    def deny(*_a: Any, **_k: Any) -> None:
        raise PermissionError("no /proc")

    monkeypatch.setattr(pi, "open", deny, raising=False)

    assert pi._read_rss_bytes() == 0


def test_metric_sample_value_matches_name_and_labels_and_is_none_otherwise() -> None:
    gauge = _wal_gauge(7).wal_backlog_files

    assert pi._metric_sample_value(gauge, "wal_backlog_files") == 7.0
    assert pi._metric_sample_value(gauge, "wal_backlog_files", {"x": "y"}) is None
    assert pi._metric_sample_value(gauge, "other_name") is None
    assert pi._metric_sample_value(object(), "wal_backlog_files") is None


class _UncountableFlapEvents:
    def __len__(self) -> int:
        raise TypeError("no length")


def test_flap_budget_is_not_exceeded_when_the_events_cannot_be_counted() -> None:
    md = SimpleNamespace(
        _quote_flap_events=_UncountableFlapEvents(), _quote_flap_threshold=1, _quote_flap_window_s=10.0
    )

    assert _inputs(md_service=md)._quote_flap_budget_exceeded() is False


@pytest.mark.parametrize(
    ("events", "threshold", "window", "expected"),
    [
        ([1, 2], 2, 10.0, True),
        ([1], 2, 10.0, False),
        ([1, 2], 0, 10.0, False),
        ([1, 2], 2, 0.0, False),
        (None, 2, 10.0, False),
    ],
)
def test_flap_budget_thresholds(events: Any, threshold: int, window: float, expected: bool) -> None:
    md = SimpleNamespace(_quote_flap_events=events, _quote_flap_threshold=threshold, _quote_flap_window_s=window)

    assert _inputs(md_service=md)._quote_flap_budget_exceeded() is expected


def test_wal_backlog_attribute_that_is_not_a_number_reads_as_unknown() -> None:
    inputs = _inputs(recorder=SimpleNamespace(wal_backlog_files="many"))

    assert inputs._wal_backlog_files() is None


def test_wal_backlog_attribute_is_preferred_over_health() -> None:
    recorder = SimpleNamespace(wal_backlog_files=12, get_health=lambda: {"wal_backlog_files": 99})

    assert _inputs(recorder=recorder)._wal_backlog_files() == 12.0


def test_wal_backlog_falls_back_to_metrics_when_health_raises() -> None:
    def broken_health() -> dict:
        raise RuntimeError("probe failed")

    inputs = _inputs(recorder=SimpleNamespace(get_health=broken_health), metrics=_wal_gauge(9))

    assert inputs._wal_backlog_files() == 9.0


def test_wal_backlog_is_unknown_when_health_raises_and_no_metrics_exist() -> None:
    def broken_health() -> dict:
        raise RuntimeError("probe failed")

    assert _inputs(recorder=SimpleNamespace(get_health=broken_health))._wal_backlog_files() is None


@pytest.mark.parametrize("health", [["not", "a", "dict"], None, "ok", {}, {"event_counts": {}}, {"event_counts": []}])
def test_wal_backlog_falls_through_to_metrics_when_health_has_no_backlog_figure(health: Any) -> None:
    inputs = _inputs(recorder=SimpleNamespace(get_health=lambda: health), metrics=_wal_gauge(4))

    assert inputs._wal_backlog_files() == 4.0


@pytest.mark.parametrize(
    "health",
    [{"wal_backlog_files": "lots"}, {"event_counts": {"wal_fallback": "lots"}}],
)
def test_wal_backlog_is_unknown_when_health_figure_is_not_numeric(health: dict) -> None:
    inputs = _inputs(recorder=SimpleNamespace(get_health=lambda: health), metrics=_wal_gauge(4))

    assert inputs._wal_backlog_files() is None


def test_wal_backlog_reads_the_health_figures() -> None:
    assert _inputs(recorder=SimpleNamespace(get_health=lambda: {"wal_backlog_files": "3"}))._wal_backlog_files() == 3.0
    assert (
        _inputs(recorder=SimpleNamespace(get_health=lambda: {"event_counts": {"wal_fallback": 8}}))._wal_backlog_files()
        == 8.0
    )


def test_boot_grace_logs_once_and_suppresses_until_it_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    logger = MagicMock()
    monkeypatch.setattr(pi, "logger", logger)
    clock = {"now": 1000.0}
    monkeypatch.setattr(pi.timebase, "now_s", lambda: clock["now"])
    inputs = _inputs(recorder_data_loss_boot_grace_s=60.0)
    inputs._boot_ts_s = 1000.0

    clock["now"] = 1010.0
    assert inputs._within_data_loss_boot_grace() is True
    clock["now"] = 1020.0
    assert inputs._within_data_loss_boot_grace() is True
    clock["now"] = 1060.0
    assert inputs._within_data_loss_boot_grace() is False

    logger.warning.assert_called_once_with("recorder_data_loss_suppressed_boot_grace", elapsed_s=10.0, grace_s=60.0)


def test_data_loss_is_reported_once_the_boot_grace_has_passed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pi.timebase, "now_s", lambda: 5000.0)
    recorder = SimpleNamespace(get_health=lambda: {"state": "data_loss"})
    inputs = _inputs(recorder=recorder, recorder_data_loss_boot_grace_s=60.0)
    inputs._boot_ts_s = 1000.0

    assert inputs._recorder_reason() == "recorder_data_loss"
