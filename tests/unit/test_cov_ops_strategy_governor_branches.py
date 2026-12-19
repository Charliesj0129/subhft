"""StrategyHealthGovernor failure, metric-absence and legacy-token branches."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from structlog.testing import capture_logs

from hft_platform.ops import strategy_governor as sg
from hft_platform.ops.autonomy import AutonomyMode
from hft_platform.ops.strategy_governor import StrategyHealthGovernor

STRATEGY = "mm_alpha"


class Gauge:
    def __init__(self, fail_on: str | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any], float | None]] = []
        self._fail_on = fail_on
        self._labels: dict[str, Any] = {}

    def labels(self, **labels: Any) -> Gauge:
        if self._fail_on == "labels":
            raise RuntimeError("labels exploded")
        self._labels = labels
        return self

    def set(self, value: float) -> None:
        if self._fail_on == "set":
            raise RuntimeError("set exploded")
        self.calls.append(("set", self._labels, value))

    def inc(self) -> None:
        self.calls.append(("inc", self._labels, None))


class RecordingWriter:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def record_transition(self, **kwargs: Any) -> None:
        self.records.append(kwargs)


def make_metrics(**extra: Any) -> SimpleNamespace:
    base = {
        "autonomy_transitions_total": Gauge(),
        "strategy_quarantine_active": Gauge(),
        "autonomy_mode": Gauge(),
        "manual_rearm_required": Gauge(),
    }
    base.update(extra)
    return SimpleNamespace(**base)


def make_governor(metrics: Any = None, writer: Any = "recording") -> StrategyHealthGovernor:
    return StrategyHealthGovernor(
        metrics=metrics or make_metrics(), evidence_writer=RecordingWriter() if writer == "recording" else writer
    )


def events(logs: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    return [entry for entry in logs if entry["event"] == name]


def test_a_failing_undurable_gauge_never_breaks_the_latch():
    metrics = make_metrics(strategy_quarantine_undurable=Gauge(fail_on="labels"))
    governor = make_governor(metrics)

    transition = governor.quarantine(STRATEGY, reason="drawdown")

    assert transition.to_mode is AutonomyMode.STRATEGY_QUARANTINED
    assert governor.is_quarantined(STRATEGY) is True
    assert governor.quarantine_token(STRATEGY) is not None
    assert governor.undurable_quarantines == frozenset()


def test_missing_undurable_gauge_still_tracks_undurable_state():
    governor = make_governor()
    governor.quarantine(STRATEGY, reason="drawdown")
    token = governor.quarantine_token(STRATEGY)

    governor._mark_durability(STRATEGY, token=token, durable=False)

    assert governor.undurable_quarantines == frozenset({STRATEGY})

    governor._mark_durability(STRATEGY, token=token, durable=True)

    assert governor.undurable_quarantines == frozenset()


def test_a_completion_for_a_superseded_token_is_ignored_and_logged():
    governor = make_governor()
    governor.quarantine(STRATEGY, reason="drawdown")
    live_token = governor.quarantine_token(STRATEGY)

    with capture_logs() as logs:
        governor._mark_durability(STRATEGY, token="stale-token", durable=True)
        governor._mark_durability("unknown", token="whatever", durable=False)

    assert governor.undurable_quarantines == frozenset()
    stale = events(logs, "strategy_quarantine_durability_stale")
    assert [(e["strategy_id"], e["live_token"]) for e in stale] == [(STRATEGY, live_token), ("unknown", None)]


@pytest.mark.asyncio
async def test_a_cancelled_write_leaves_the_latch_marked_undurable():
    governor = make_governor()
    governor.quarantine(STRATEGY, reason="drawdown")
    token = governor.quarantine_token(STRATEGY)
    task = asyncio.get_running_loop().create_future()
    task.cancel()

    governor._log_persist_outcome(STRATEGY, token, task)

    assert governor.undurable_quarantines == frozenset({STRATEGY})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({}, id="no-counter"),
        pytest.param({"strategy_quarantine_persist_failed_total": Gauge()}, id="counter"),
        pytest.param({"strategy_quarantine_persist_failed_total": Gauge(fail_on="labels")}, id="counter-explodes"),
    ],
)
async def test_a_failed_write_is_logged_counted_and_marks_the_latch_undurable(extra):
    metrics = make_metrics(**extra)
    governor = make_governor(metrics)
    governor.quarantine(STRATEGY, reason="drawdown")
    token = governor.quarantine_token(STRATEGY)
    task = asyncio.get_running_loop().create_future()
    task.set_exception(OSError("disk full"))

    with capture_logs() as logs:
        governor._log_persist_outcome(STRATEGY, token, task)

    assert governor.undurable_quarantines == frozenset({STRATEGY})
    failed = events(logs, "strategy_quarantine_persist_failed")
    assert [(e["error"], e["error_type"]) for e in failed] == [("disk full", "OSError")]
    counter = extra.get("strategy_quarantine_persist_failed_total")
    if counter is not None and counter._fail_on is None:
        assert counter.calls == [("inc", {"strategy": STRATEGY}, None)]


@pytest.mark.asyncio
async def test_quarantine_async_survives_an_executor_that_refuses_the_write(monkeypatch):
    class RefusingLoop:
        def run_in_executor(self, executor: Any, func: Any) -> None:
            raise RuntimeError("cannot schedule new futures after shutdown")

    monkeypatch.setattr(sg.asyncio, "get_running_loop", lambda: RefusingLoop())
    governor = make_governor()

    with capture_logs() as logs:
        transition = await governor.quarantine_async(STRATEGY, reason="drawdown")

    assert transition.reason == "drawdown"
    assert governor.is_quarantined(STRATEGY) is True
    assert governor.undurable_quarantines == frozenset({STRATEGY})
    assert [e["strategy_id"] for e in events(logs, "strategy_quarantine_persist_not_scheduled")] == [STRATEGY]
    assert governor._persist_tasks == set()


def test_rearm_retires_the_undurable_gauge_and_survives_a_gauge_failure():
    gauge = Gauge(fail_on="set")
    metrics = make_metrics(strategy_quarantine_undurable=gauge)
    governor = make_governor(metrics)
    governor.quarantine(STRATEGY, reason="drawdown")
    token = governor.quarantine_token(STRATEGY)
    governor._undurable[STRATEGY] = token

    cleared, persist = governor._clear_quarantine(STRATEGY, expected_token=token, request_id="req-1")

    assert cleared is True
    assert governor.is_quarantined(STRATEGY) is False
    assert governor.undurable_quarantines == frozenset()
    persist()


def test_rearm_without_an_undurable_gauge_still_clears():
    governor = make_governor()
    governor.quarantine(STRATEGY, reason="drawdown")
    token = governor.quarantine_token(STRATEGY)
    governor._undurable[STRATEGY] = token

    assert governor.rearm(STRATEGY, expected_token=token, request_id=None) is True

    assert governor.undurable_quarantines == frozenset()
    assert governor.is_quarantined(STRATEGY) is False


def test_rearm_without_an_evidence_writer_records_nothing_and_does_not_fail():
    governor = make_governor(writer=None)
    governor.evidence_writer = None
    governor.quarantine(STRATEGY, reason="drawdown")
    token = governor.quarantine_token(STRATEGY)

    cleared, persist = governor._clear_quarantine(STRATEGY, expected_token=token, request_id="req-2")

    assert cleared is True
    assert persist() is None
    assert governor.is_quarantined(STRATEGY) is False


def test_rearm_with_a_wrong_token_changes_nothing():
    writer = RecordingWriter()
    governor = make_governor(writer=writer)
    governor.quarantine(STRATEGY, reason="drawdown")
    records_before = len(writer.records)

    assert governor.rearm(STRATEGY, expected_token="not-the-token") is False

    assert governor.is_quarantined(STRATEGY) is True
    assert len(writer.records) == records_before


class FalsyMetrics:
    """A metrics handle that is falsy, so the setters must return before touching any gauge."""

    def __init__(self) -> None:
        self.strategy_quarantine_active = Gauge(fail_on="labels")
        self.autonomy_mode = Gauge(fail_on="labels")
        self.manual_rearm_required = Gauge(fail_on="labels")

    def __bool__(self) -> bool:
        return False


def test_gauge_setters_do_nothing_when_metrics_are_falsy():
    governor = make_governor()
    governor.metrics = FalsyMetrics()

    governor._set_strategy_quarantine_active(STRATEGY, active=True)
    governor._set_strategy_scope_state()


def test_active_gauge_setter_skips_a_registry_without_that_gauge():
    governor = make_governor(SimpleNamespace(autonomy_mode=Gauge()))

    governor._set_strategy_quarantine_active(STRATEGY, active=True)

    assert governor.metrics.autonomy_mode.calls == []


@pytest.mark.parametrize(
    ("present", "latched", "expected_mode", "expected_rearm"),
    [
        pytest.param("autonomy_mode", False, 0, None, id="mode-only-normal"),
        pytest.param("autonomy_mode", True, 1, None, id="mode-only-quarantined"),
        pytest.param("manual_rearm_required", False, None, 0, id="rearm-only-normal"),
        pytest.param("manual_rearm_required", True, None, 1, id="rearm-only-quarantined"),
    ],
)
def test_scope_state_sets_only_the_gauges_the_registry_has(present, latched, expected_mode, expected_rearm):
    gauge = Gauge()
    governor = make_governor(SimpleNamespace(**{present: gauge}))
    if latched:
        governor._quarantined[STRATEGY] = SimpleNamespace(token="t")

    governor._set_strategy_scope_state()

    assert gauge.calls == [
        ("set", {"scope": "strategy"}, expected_mode if present == "autonomy_mode" else expected_rearm)
    ]


LEGACY_TOKEN = "run-a:mm_alpha:1"
DISK_TOKEN = "run-b:mm_alpha:9"


def write_state(path: Path, strategies: Any) -> None:
    state = {"platform": {"manual_rearm_required": False}, "strategies": strategies}
    path.write_text(json.dumps(state), encoding="utf-8")


def test_legacy_token_persist_gives_a_tokenless_entry_its_identity(tmp_path):
    path = tmp_path / "runtime_state.json"
    write_state(path, {STRATEGY: {"manual_rearm_required": True}})
    governor = make_governor()

    with capture_logs() as logs:
        governor._persist_legacy_tokens({STRATEGY: LEGACY_TOKEN}, state_path=path)

    stored = json.loads(path.read_text(encoding="utf-8"))["strategies"][STRATEGY]
    assert stored["quarantine_token"] == LEGACY_TOKEN
    assert [e["strategy_ids"] for e in events(logs, "strategy_quarantine_legacy_tokens_minted")] == [[STRATEGY]]


@pytest.mark.parametrize(
    ("state", "message"),
    [
        pytest.param({"platform": {"manual_rearm_required": False}}, "has no 'strategies' section", id="missing"),
        pytest.param(
            {"platform": {"manual_rearm_required": False}, "strategies": ["not", "a", "dict"]},
            "type list, not an object",
            id="wrong-type",
        ),
    ],
)
def test_legacy_token_persist_refuses_a_state_whose_strategies_section_is_unusable(tmp_path, state, message):
    path = tmp_path / "runtime_state.json"
    path.write_text(json.dumps(state), encoding="utf-8")
    governor = make_governor()

    with capture_logs() as logs:
        governor._persist_legacy_tokens({STRATEGY: LEGACY_TOKEN}, state_path=path)

    assert json.loads(path.read_text(encoding="utf-8")) == state
    failed = events(logs, "strategy_quarantine_legacy_token_persist_failed")
    assert len(failed) == 1
    assert message in failed[0]["error"]
    assert events(logs, "strategy_quarantine_legacy_tokens_minted") == []


@pytest.mark.parametrize(
    "entry",
    [
        pytest.param("corrupt", id="entry-not-a-dict"),
        pytest.param({"quarantine_token": LEGACY_TOKEN}, id="same-token-already-on-disk"),
        pytest.param({"quarantine_token": ""}, id="empty-token-is-not-adopted"),
        pytest.param({"quarantine_token": 7}, id="non-string-token-is-not-adopted"),
    ],
)
def test_legacy_token_persist_does_not_overwrite_or_adopt_in_these_cases(tmp_path, entry):
    path = tmp_path / "runtime_state.json"
    write_state(path, {STRATEGY: entry})
    governor = make_governor()
    governor._quarantined[STRATEGY] = SimpleNamespace(token=LEGACY_TOKEN)

    with capture_logs() as logs:
        governor._persist_legacy_tokens({STRATEGY: LEGACY_TOKEN}, state_path=path)

    assert json.loads(path.read_text(encoding="utf-8"))["strategies"][STRATEGY] == entry
    assert governor._quarantined[STRATEGY].token == LEGACY_TOKEN
    assert events(logs, "strategy_quarantine_legacy_token_adopted") == []


def test_legacy_token_persist_adopts_a_token_another_start_already_wrote(tmp_path):
    path = tmp_path / "runtime_state.json"
    write_state(path, {STRATEGY: {"quarantine_token": DISK_TOKEN}})
    governor = make_governor()
    governor.quarantine(STRATEGY, reason="drawdown")
    minted = governor.quarantine_token(STRATEGY)

    governor._persist_legacy_tokens({STRATEGY: minted}, state_path=path)

    assert governor.quarantine_token(STRATEGY) == DISK_TOKEN
    assert governor.owns_token(DISK_TOKEN) is True
    assert minted not in governor._restored_tokens


def test_legacy_token_adoption_for_a_strategy_not_held_changes_no_latch(tmp_path):
    path = tmp_path / "runtime_state.json"
    write_state(path, {STRATEGY: {"quarantine_token": DISK_TOKEN}})
    governor = make_governor()

    with capture_logs() as logs:
        governor._persist_legacy_tokens({STRATEGY: LEGACY_TOKEN}, state_path=path)

    assert governor.is_quarantined(STRATEGY) is False
    assert governor.owns_token(DISK_TOKEN) is False
    assert [e["strategy_ids"] for e in events(logs, "strategy_quarantine_legacy_token_adopted")] == [[STRATEGY]]
    assert events(logs, "strategy_quarantine_legacy_tokens_minted") == []


def test_legacy_token_persist_failure_is_logged_and_never_raised(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("a file where a directory is needed", encoding="utf-8")
    governor = make_governor()

    with capture_logs() as logs:
        governor._persist_legacy_tokens({STRATEGY: LEGACY_TOKEN}, state_path=blocker / "runtime_state.json")

    failed = events(logs, "strategy_quarantine_legacy_token_persist_failed")
    assert [e["strategy_ids"] for e in failed] == [[STRATEGY]]
    assert failed[0]["error"]
    assert events(logs, "strategy_quarantine_legacy_tokens_minted") == []
