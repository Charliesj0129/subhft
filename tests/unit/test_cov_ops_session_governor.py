"""Coverage tests for hft_platform.ops.session_governor: fail-closed phases, flatten retry guards, lifecycle."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

from hft_platform.ops import session_governor as sg
from hft_platform.ops.session_governor import SessionGovernor, SessionPhase, TrackGate

DAY_SCHEDULE = [
    {"time": "08:30", "phase": "pre_open"},
    {"time": "08:45", "phase": "open"},
    {"time": "13:30", "phase": "close_only"},
    {"time": "13:45", "phase": "closed"},
]


@pytest.fixture
def fake_logger(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    logger = MagicMock()
    monkeypatch.setattr(sg, "logger", logger)
    return logger


def _config(tmp_path: Path, tracks: Any) -> Path:
    path = tmp_path / "session_governor.yaml"
    path.write_text(yaml.safe_dump({"tracks": tracks}), encoding="utf-8")
    return path


def _governor(tmp_path: Path, tracks: Any = None, **kwargs: Any) -> SessionGovernor:
    if tracks is None:
        tracks = {"fut": {"symbols": ["TMFL6"], "schedule": DAY_SCHEDULE}}
    return SessionGovernor(config_path=_config(tmp_path, tracks), **kwargs)


def _failed_task(track: str | None = "fut", retries: int = 0) -> SimpleNamespace:
    task = SimpleNamespace(cancelled=lambda: False, exception=lambda: RuntimeError("broker rejected"))
    if track is not None:
        task._flatten_track_name = track
    task._flatten_retry_count = retries
    return task


def test_register_symbol_and_root_ignore_a_repeated_track() -> None:
    gate = TrackGate()

    gate.register_symbol("TMFL6", "fut")
    gate.register_symbol("TMFL6", "fut")
    gate.register_root("TMF", "fut")
    gate.register_root("TMF", "fut")

    assert gate.symbol_to_track == {"TMFL6": ["fut"]}
    assert gate._root_to_tracks == {"TMF": ["fut"]}


def test_root_resolution_is_memoised_until_the_cap_and_still_correct_past_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(TrackGate, "_MAX_RESOLVED_SYMBOLS", 1)
    gate = TrackGate()
    gate.register_root("TMF", "fut")
    gate.set_track_phase("fut", SessionPhase.OPEN)

    assert gate.get_phase("TMFL6") is SessionPhase.OPEN
    assert gate.symbol_to_track == {"TMFL6": ["fut"]}

    assert gate.get_phase("TMFM6") is SessionPhase.OPEN
    assert "TMFM6" not in gate.symbol_to_track


def test_unknown_symbol_is_closed_and_warned_once(fake_logger: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HFT_TRACK_GATE_DEFAULT_OPEN", raising=False)
    gate = TrackGate()

    assert gate.get_phase("ZZZZ") is SessionPhase.CLOSED
    assert gate.get_phase("ZZZZ") is SessionPhase.CLOSED

    fake_logger.warning.assert_called_once_with(
        "track_gate_unknown_symbol_blocked", symbol="ZZZZ", default_phase="CLOSED"
    )


@pytest.mark.parametrize("tracks", [["a", "b"], "just text"])
def test_malformed_track_config_is_logged_and_registers_nothing(
    tmp_path: Path, fake_logger: MagicMock, tracks: Any
) -> None:
    governor = _governor(tmp_path, tracks)

    assert governor._tracks == {}
    assert governor.get_phase("TMFL6") is SessionPhase.CLOSED
    assert fake_logger.error.call_args.args == ("session_governor_config_load_failed",)


def test_unparseable_yaml_is_logged_and_leaves_every_symbol_closed(tmp_path: Path, fake_logger: MagicMock) -> None:
    path = tmp_path / "session_governor.yaml"
    path.write_text("tracks: [unclosed", encoding="utf-8")

    governor = SessionGovernor(config_path=path)

    assert governor._tracks == {}
    assert fake_logger.error.call_args.args == ("session_governor_config_load_failed",)
    assert governor.get_phase("TMFL6") is SessionPhase.CLOSED


def test_get_phase_delegates_to_the_track_gate(tmp_path: Path) -> None:
    governor = _governor(tmp_path)

    assert governor.get_phase("TMFL6") is SessionPhase.INIT
    governor.transition_track("fut", SessionPhase.OPEN)
    assert governor.get_phase("TMFL6") is SessionPhase.OPEN


def test_track_without_a_schedule_is_closed_at_any_time(tmp_path: Path) -> None:
    governor = _governor(tmp_path, {"empty": {"symbols": ["A"]}})

    assert governor._schedule_points("empty", datetime(2026, 12, 17, 10, 0)) == []
    assert governor._phase_for_dt("empty", datetime(2026, 12, 17, 10, 0)) is SessionPhase.CLOSED
    assert governor._phase_for_dt("not_a_track", datetime(2026, 12, 17, 10, 0)) is SessionPhase.CLOSED


def test_invalid_phase_name_in_the_schedule_is_rejected_with_the_valid_names(tmp_path: Path) -> None:
    governor = _governor(tmp_path, {"bad": {"symbols": ["A"], "schedule": [{"time": "09:00", "phase": "lunch"}]}})

    with pytest.raises(
        ValueError, match="Invalid session phase 'lunch'.*close_only, closed, force_flat, open, pre_open"
    ):
        governor._phase_for_dt("bad", datetime(2026, 12, 17, 10, 0))


@pytest.mark.parametrize(
    ("hour", "minute", "expected"),
    [
        (8, 0, SessionPhase.CLOSED),
        (8, 30, SessionPhase.PRE_OPEN),
        (9, 0, SessionPhase.OPEN),
        (13, 30, SessionPhase.CLOSE_ONLY),
        (14, 0, SessionPhase.CLOSED),
    ],
)
def test_naive_datetime_is_read_as_taipei_local_time(
    tmp_path: Path, hour: int, minute: int, expected: SessionPhase
) -> None:
    governor = _governor(tmp_path)

    assert governor._phase_for_dt("fut", datetime(2026, 12, 17, hour, minute)) is expected


def test_transition_to_the_current_phase_is_a_no_op(tmp_path: Path) -> None:
    governor = _governor(tmp_path)
    callback = MagicMock()
    governor.register_phase_callback(callback)

    governor.transition_track("fut", SessionPhase.INIT)

    callback.assert_not_called()
    assert governor.track_gate.track_phases == {"fut": SessionPhase.INIT}


def test_phase_callback_error_is_logged_and_later_callbacks_still_run(tmp_path: Path, fake_logger: MagicMock) -> None:
    governor = _governor(tmp_path)
    second = MagicMock()

    def broken(*_args: Any) -> None:
        raise RuntimeError("callback bug")

    governor.register_phase_callback(broken)
    governor.register_phase_callback(second)

    governor.transition_track("fut", SessionPhase.OPEN)

    fake_logger.error.assert_called_once_with("session_phase_callback_error", error="callback bug")
    second.assert_called_once_with("fut", SessionPhase.INIT, SessionPhase.OPEN)
    assert governor.get_phase("TMFL6") is SessionPhase.OPEN


def test_force_flat_without_a_running_loop_warns_and_does_not_flatten(tmp_path: Path, fake_logger: MagicMock) -> None:
    flattener = MagicMock()
    governor = _governor(tmp_path, position_flattener=flattener)
    callback = MagicMock()
    governor.register_phase_callback(callback)

    governor.transition_track("fut", SessionPhase.FORCE_FLAT)

    flattener.flatten_track.assert_not_called()
    fake_logger.warning.assert_called_once_with("session_force_flat_without_running_loop", track="fut")
    callback.assert_called_once_with("fut", SessionPhase.INIT, SessionPhase.FORCE_FLAT)


def test_force_flat_on_an_unconfigured_track_flips_the_phase_without_flattening(tmp_path: Path) -> None:
    flattener = MagicMock()
    governor = _governor(tmp_path, position_flattener=flattener)
    callback = MagicMock()
    governor.register_phase_callback(callback)

    governor.transition_track("ghost", SessionPhase.FORCE_FLAT)

    flattener.flatten_track.assert_not_called()
    assert governor.track_gate.track_phases["ghost"] is SessionPhase.FORCE_FLAT
    callback.assert_called_once_with("ghost", SessionPhase.INIT, SessionPhase.FORCE_FLAT)


@pytest.mark.asyncio
async def test_force_flat_flattens_the_track_symbols_on_the_running_loop(tmp_path: Path) -> None:
    flattener = SimpleNamespace(flatten_track=AsyncMock())
    governor = _governor(tmp_path, position_flattener=flattener)

    governor.transition_track("fut", SessionPhase.FORCE_FLAT)
    await asyncio.sleep(0)

    flattener.flatten_track.assert_awaited_once_with("fut", ["TMFL6"])


def test_failed_flatten_notification_error_is_logged_and_the_retry_still_gets_considered(
    tmp_path: Path, fake_logger: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatcher = MagicMock()
    flattener = MagicMock()
    governor = _governor(tmp_path, notification_dispatcher=dispatcher, position_flattener=flattener)

    def broken_spawn(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("no retained tasks")

    monkeypatch.setattr(sg, "spawn_retained", broken_spawn)

    governor._on_flatten_task_done(_failed_task())

    fake_logger.warning.assert_any_call("session_flatten_notify_failed", error="no retained tasks")
    dispatcher.notify_flatten_result.assert_called_once_with(
        scope="fut",
        fully_closed=0,
        partially_closed=0,
        failed=1,
        failed_symbols=["flatten_exception: RuntimeError"],
    )
    flattener.flatten_track.assert_not_called()


def test_flatten_retry_is_skipped_when_there_is_no_running_loop(tmp_path: Path, fake_logger: MagicMock) -> None:
    flattener = MagicMock()
    governor = _governor(tmp_path, position_flattener=flattener)

    governor._on_flatten_task_done(_failed_task())

    flattener.flatten_track.assert_not_called()
    events = [call.args[0] for call in fake_logger.warning.call_args_list]
    assert events == ["session_flatten_task_retry"]


def test_flatten_retry_is_skipped_for_a_track_that_is_no_longer_configured(
    tmp_path: Path, fake_logger: MagicMock
) -> None:
    flattener = MagicMock()
    governor = _governor(tmp_path, position_flattener=flattener)

    governor._on_flatten_task_done(_failed_task(track="ghost"))

    flattener.flatten_track.assert_not_called()
    fake_logger.warning.assert_not_called()
    fake_logger.critical.assert_called_once()


def test_flatten_retry_is_not_attempted_past_the_limit(tmp_path: Path, fake_logger: MagicMock) -> None:
    flattener = MagicMock()
    governor = _governor(tmp_path, position_flattener=flattener)

    governor._on_flatten_task_done(_failed_task(retries=SessionGovernor._MAX_FLATTEN_RETRIES))

    flattener.flatten_track.assert_not_called()
    fake_logger.warning.assert_not_called()


@pytest.mark.asyncio
async def test_failed_flatten_task_is_retried_on_the_running_loop_with_an_incremented_count(tmp_path: Path) -> None:
    flattener = SimpleNamespace(flatten_track=AsyncMock())
    governor = _governor(tmp_path, position_flattener=flattener)

    governor._on_flatten_task_done(_failed_task(retries=1))
    await asyncio.sleep(0)

    flattener.flatten_track.assert_awaited_once_with("fut", ["TMFL6"])


def test_cancelled_flatten_task_is_logged_and_not_retried(tmp_path: Path, fake_logger: MagicMock) -> None:
    flattener = MagicMock()
    governor = _governor(tmp_path, position_flattener=flattener)

    governor._on_flatten_task_done(SimpleNamespace(cancelled=lambda: True))

    fake_logger.warning.assert_called_once_with("session_flatten_task_cancelled")
    flattener.flatten_track.assert_not_called()


@pytest.mark.asyncio
async def test_start_is_idempotent_while_the_loop_runs_and_stop_cancels_it(tmp_path: Path) -> None:
    governor = _governor(tmp_path)

    await governor.start()
    first = governor._task
    await governor.start()

    assert first is not None
    assert governor._task is first
    assert governor._running is True

    await governor.stop()

    assert first.done()
    assert governor._task is None
    assert governor._running is False


@pytest.mark.asyncio
async def test_stop_without_a_task_only_clears_the_running_flag(tmp_path: Path) -> None:
    governor = _governor(tmp_path)
    governor._running = True

    await governor.stop()

    assert governor._running is False
    assert governor._task is None


@pytest.mark.asyncio
async def test_stop_swallows_cancellation_of_the_governor_task(tmp_path: Path) -> None:
    governor = _governor(tmp_path)
    governor._task = asyncio.create_task(asyncio.Event().wait())

    await governor.stop()

    assert governor._task is None


class _FixedDatetime(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> datetime:
        return cls(2026, 12, 17, 10, 0, tzinfo=tz)


@pytest.mark.asyncio
async def test_run_applies_the_scheduled_phase_and_leaves_cleanly_when_running_is_cleared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_logger: MagicMock
) -> None:
    governor = _governor(tmp_path)
    monkeypatch.setattr(sg, "datetime", _FixedDatetime)
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)
        governor._running = False

    monkeypatch.setattr(sg, "asyncio", SimpleNamespace(sleep=fake_sleep, CancelledError=asyncio.CancelledError))

    await governor.run()

    assert governor.get_phase("TMFL6") is SessionPhase.OPEN
    assert sleeps == [governor._poll_interval_s]
    assert governor._running is False
    assert [c.args[0] for c in fake_logger.info.call_args_list if c.args[0].startswith("session_governor_st")] == [
        "session_governor_started",
        "session_governor_stopped",
    ]
