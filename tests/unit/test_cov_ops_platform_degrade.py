"""Behaviour of PlatformDegradeController branches that the reduce-only latch tests leave unexercised."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from structlog.testing import capture_logs

from hft_platform.contracts.strategy import IntentType
from hft_platform.ops import platform_degrade as pd
from hft_platform.ops.autonomy import AutonomyMode
from hft_platform.ops.platform_degrade import PlatformDegradeController

SECOND_NS = 1_000_000_000
AUTO_REASON = "feed_gap_exceeded"
OTHER_AUTO_REASON = "redis_unhealthy"
MANUAL_REASON = "recorder_data_loss"


class RecordingWriter:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def record_transition(self, **kwargs: Any) -> None:
        self.records.append(kwargs)


class Gauge:
    def __init__(self) -> None:
        self.values: list[float] = []
        self.labels_seen: list[dict[str, Any]] = []

    def labels(self, **labels: Any) -> Gauge:
        self.labels_seen.append(labels)
        return self

    def set(self, value: float) -> None:
        self.values.append(value)

    def inc(self) -> None:
        self.values.append(1)


def full_metrics() -> SimpleNamespace:
    return SimpleNamespace(
        autonomy_mode=Gauge(),
        platform_reduce_only_active=Gauge(),
        manual_rearm_required=Gauge(),
        autonomy_transitions_total=Gauge(),
    )


def controller(
    monkeypatch: pytest.MonkeyPatch,
    *,
    writer: Any = "recording",
    metrics: Any = None,
    **kwargs: Any,
) -> PlatformDegradeController:
    if writer == "recording":
        writer = RecordingWriter()
    if writer is None:
        monkeypatch.setattr(pd, "get_shared_autonomy_evidence_writer", lambda: None)
    if metrics is None:
        monkeypatch.setattr(PlatformDegradeController, "_default_metrics", staticmethod(lambda: None))
    return PlatformDegradeController(metrics=metrics, evidence_writer=writer, **kwargs)


def test_default_metrics_is_none_when_the_registry_cannot_be_built(monkeypatch):
    def broken_get() -> Any:
        raise RuntimeError("registry unavailable")

    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", broken_get)

    assert PlatformDegradeController._default_metrics() is None


@pytest.mark.asyncio
async def test_enter_async_without_a_writer_latches_in_memory_and_persists_nothing(monkeypatch):
    ctrl = controller(monkeypatch, writer=None)

    transition = await ctrl.enter_reduce_only_async(reason=AUTO_REASON)

    assert ctrl.reduce_only_active is True
    assert ctrl.allow_open() is False
    assert transition.to_mode is AutonomyMode.PLATFORM_REDUCE_ONLY
    assert transition.manual_rearm_required is False


def test_repeated_reason_is_logged_at_most_once_per_interval(monkeypatch):
    ticks = iter([100 * SECOND_NS, 110 * SECOND_NS, 161 * SECOND_NS])
    monkeypatch.setattr(pd, "time", SimpleNamespace(monotonic_ns=lambda: next(ticks)))
    writer = RecordingWriter()
    ctrl = controller(monkeypatch, writer=writer)
    first = ctrl.enter_reduce_only(reason=AUTO_REASON)

    with capture_logs() as logs:
        repeats = [ctrl.enter_reduce_only(reason=AUTO_REASON) for _ in range(3)]

    assert all(repeat is first for repeat in repeats)
    assert len(writer.records) == 1
    logged = [entry for entry in logs if entry["event"] == "platform_reduce_only_reason_active"]
    assert len(logged) == 2
    assert all(entry["reason"] == AUTO_REASON for entry in logged)


def test_enter_and_exit_without_metrics_still_persist_both_transitions(monkeypatch):
    writer = RecordingWriter()
    ctrl = controller(monkeypatch, writer=writer)

    entered = ctrl.enter_reduce_only(reason=MANUAL_REASON)
    exited = ctrl.exit_reduce_only(reason="operator_ok")

    assert entered.manual_rearm_required is True
    assert exited.to_mode is AutonomyMode.NORMAL
    assert ctrl.reduce_only_active is False
    assert [(r["mode"], r["manual_rearm_required"]) for r in writer.records] == [
        (AutonomyMode.PLATFORM_REDUCE_ONLY.value, True),
        (AutonomyMode.NORMAL.value, False),
    ]


def test_enter_and_exit_report_transitions_and_gauges_to_metrics(monkeypatch):
    metrics = full_metrics()
    ctrl = controller(monkeypatch, metrics=metrics)

    ctrl.enter_reduce_only(reason=MANUAL_REASON)
    ctrl.exit_reduce_only(reason="operator_ok")

    assert metrics.autonomy_transitions_total.values == [1, 1]
    assert metrics.platform_reduce_only_active.values == [0, 1, 0]
    assert metrics.manual_rearm_required.values == [0, 1, 0]
    assert metrics.autonomy_mode.values == [
        pd._AUTONOMY_MODE_VALUES[AutonomyMode.NORMAL],
        pd._AUTONOMY_MODE_VALUES[AutonomyMode.PLATFORM_REDUCE_ONLY],
        pd._AUTONOMY_MODE_VALUES[AutonomyMode.NORMAL],
    ]
    assert metrics.autonomy_mode.labels_seen[0] == {"scope": "platform"}


@pytest.mark.parametrize(
    "present",
    [
        pytest.param((), id="no-gauges"),
        pytest.param(("autonomy_mode",), id="mode-only"),
        pytest.param(("platform_reduce_only_active",), id="active-only"),
        pytest.param(("manual_rearm_required",), id="rearm-only"),
    ],
)
def test_metric_sync_touches_only_the_gauges_the_registry_provides(monkeypatch, present):
    metrics = SimpleNamespace(**{name: Gauge() for name in present})

    controller(monkeypatch, metrics=metrics)

    assert set(vars(metrics)) == set(present)
    assert all(gauge.values == [0] for gauge in vars(metrics).values())


def test_exit_when_not_latched_changes_nothing_and_persists_nothing(monkeypatch):
    writer = RecordingWriter()
    ctrl = controller(monkeypatch, writer=writer)

    ctrl.exit_reduce_only(reason="spurious")

    assert ctrl.reduce_only_active is False
    assert ctrl.last_transition is None
    assert writer.records == []


@pytest.mark.asyncio
async def test_exit_async_when_not_latched_changes_nothing_and_persists_nothing(monkeypatch):
    writer = RecordingWriter()
    ctrl = controller(monkeypatch, writer=writer)

    await ctrl.exit_reduce_only_async(reason="spurious")

    assert ctrl.reduce_only_active is False
    assert writer.records == []


@pytest.mark.asyncio
async def test_exit_without_a_writer_releases_the_latch_in_both_call_styles(monkeypatch):
    ctrl = controller(monkeypatch, writer=None)
    ctrl.enter_reduce_only(reason=AUTO_REASON)

    ctrl.exit_reduce_only(reason="operator_ok")

    assert ctrl.reduce_only_active is False
    await ctrl.enter_reduce_only_async(reason=AUTO_REASON)
    assert ctrl.reduce_only_active is True

    await ctrl.exit_reduce_only_async(reason="operator_ok")

    assert ctrl.reduce_only_active is False
    assert ctrl.allow_open() is True


@pytest.mark.asyncio
async def test_force_clear_async_when_not_latched_returns_none(monkeypatch):
    writer = RecordingWriter()
    ctrl = controller(monkeypatch, writer=writer)

    assert await ctrl.force_clear_async(reason="operator", current_reasons=[AUTO_REASON]) is None

    assert ctrl.reduce_only_active is False
    assert writer.records == []


@pytest.mark.asyncio
async def test_force_clear_async_reapplies_still_firing_reasons_and_records_every_step_in_order(monkeypatch):
    writer = RecordingWriter()
    ctrl = controller(monkeypatch, writer=writer)
    ctrl.enter_reduce_only(reason=MANUAL_REASON)

    transition = await ctrl.force_clear_async(reason="operator", current_reasons=[AUTO_REASON, MANUAL_REASON])

    assert transition is not None
    assert transition.reason == "manual_force_clear:operator"
    assert ctrl.reduce_only_active is True
    assert ctrl._active_reasons == {AUTO_REASON, MANUAL_REASON}
    assert [(r["mode"], r["reason"], r["manual_rearm_required"]) for r in writer.records] == [
        (AutonomyMode.PLATFORM_REDUCE_ONLY.value, MANUAL_REASON, True),
        (AutonomyMode.NORMAL.value, "manual_force_clear:operator", False),
        (AutonomyMode.PLATFORM_REDUCE_ONLY.value, AUTO_REASON, False),
        (AutonomyMode.PLATFORM_REDUCE_ONLY.value, MANUAL_REASON, True),
    ]


@pytest.mark.asyncio
async def test_force_clear_async_without_a_writer_still_clears_and_relatches_in_memory(monkeypatch):
    ctrl = controller(monkeypatch, writer=None)
    ctrl.enter_reduce_only(reason=MANUAL_REASON)

    cleared = await ctrl.force_clear_async(reason="operator", current_reasons=[AUTO_REASON])
    assert cleared is not None
    assert ctrl._active_reasons == {AUTO_REASON}
    assert ctrl.reduce_only_active is True

    assert await ctrl.force_clear_async(reason="operator") is not None
    assert ctrl.reduce_only_active is False
    assert ctrl._active_reasons == set()


async def _recover(ctrl: PlatformDegradeController, variant: str, reasons: list[str], now_ns: int) -> bool:
    if variant == "async":
        return await ctrl.check_auto_recovery_async(current_reasons=reasons, now_ns=now_ns)
    return ctrl.check_auto_recovery(current_reasons=reasons, now_ns=now_ns)


VARIANTS = pytest.mark.parametrize("variant", ["sync", "async"])


@VARIANTS
@pytest.mark.asyncio
async def test_auto_recovery_is_a_no_op_when_not_latched_or_disabled(monkeypatch, variant):
    idle = controller(monkeypatch)
    disabled = controller(monkeypatch, auto_recovery_enabled=False)
    disabled.enter_reduce_only(reason=AUTO_REASON)

    assert await _recover(idle, variant, [], 10 * SECOND_NS) is False
    assert await _recover(disabled, variant, [], 10 * SECOND_NS) is False
    assert await _recover(disabled, variant, [], 1_000 * SECOND_NS) is False

    assert idle.reduce_only_active is False
    assert disabled.reduce_only_active is True
    assert disabled._active_reasons == {AUTO_REASON}


@VARIANTS
@pytest.mark.asyncio
async def test_auto_recovery_adds_reasons_that_start_firing_again_and_restarts_the_cooldown(monkeypatch, variant):
    ctrl = controller(monkeypatch)
    ctrl.enter_reduce_only(reason=AUTO_REASON)
    ctrl._recovery_started_ns = 5 * SECOND_NS

    recovered = await _recover(ctrl, variant, [AUTO_REASON, OTHER_AUTO_REASON], 6 * SECOND_NS)

    assert recovered is False
    assert ctrl._active_reasons == {AUTO_REASON, OTHER_AUTO_REASON}
    assert ctrl._recovery_started_ns == 0
    assert ctrl.reduce_only_active is True


@VARIANTS
@pytest.mark.asyncio
async def test_auto_recovery_never_clears_a_manual_reason(monkeypatch, variant):
    writer = RecordingWriter()
    ctrl = controller(monkeypatch, writer=writer)
    ctrl.enter_reduce_only(reason=MANUAL_REASON)
    ctrl._recovery_started_ns = 5 * SECOND_NS

    recovered = await _recover(ctrl, variant, [], 10_000 * SECOND_NS)

    assert recovered is False
    assert ctrl.reduce_only_active is True
    assert ctrl._active_reasons == {MANUAL_REASON}
    assert ctrl._recovery_started_ns == 0
    assert len(writer.records) == 1


@VARIANTS
@pytest.mark.asyncio
async def test_auto_recovery_waits_for_the_full_cooldown_then_releases_without_a_writer(monkeypatch, variant):
    ctrl = controller(monkeypatch, writer=None, auto_recovery_cooldown_s=60)
    ctrl.enter_reduce_only(reason=AUTO_REASON)

    assert await _recover(ctrl, variant, [AUTO_REASON], 1 * SECOND_NS) is False
    assert await _recover(ctrl, variant, [], 2 * SECOND_NS) is False
    assert ctrl._recovery_started_ns == 2 * SECOND_NS
    assert await _recover(ctrl, variant, [], 61 * SECOND_NS) is False
    assert ctrl.reduce_only_active is True

    assert await _recover(ctrl, variant, [], 62 * SECOND_NS) is True

    assert ctrl.reduce_only_active is False
    assert ctrl._recovery_started_ns == 0
    assert ctrl.last_transition is not None
    assert ctrl.last_transition.reason == "auto_recovery: all_reasons_cleared_60s"


def test_allow_close_is_always_true_even_while_reduce_only(monkeypatch):
    ctrl = controller(monkeypatch)
    ctrl.enter_reduce_only(reason=MANUAL_REASON)

    assert ctrl.allow_close() is True


@pytest.mark.parametrize(
    ("intent_type", "opens_risk", "allowed"),
    [
        pytest.param("NEW", True, False, id="name-new-opening"),
        pytest.param("NEW", False, True, id="name-new-closing"),
        pytest.param(0, True, False, id="int-new-opening"),
        pytest.param("CANCEL", True, True, id="name-cancel"),
        pytest.param(2, True, True, id="int-cancel"),
        pytest.param(1, True, True, id="int-amend"),
        pytest.param("FORCE_FLAT", True, True, id="name-force-flat"),
        pytest.param(IntentType.NEW, True, False, id="enum-new-opening"),
    ],
)
def test_allow_intent_normalizes_names_and_codes_while_reduce_only(monkeypatch, intent_type, opens_risk, allowed):
    ctrl = controller(monkeypatch)
    ctrl.enter_reduce_only(reason=MANUAL_REASON)

    assert ctrl.allow_intent(intent_type=intent_type, opens_risk=opens_risk) is allowed


def test_allow_intent_allows_everything_while_not_latched(monkeypatch):
    ctrl = controller(monkeypatch)

    assert ctrl.allow_intent(intent_type=IntentType.NEW, opens_risk=True) is True


@pytest.mark.parametrize("bogus", ["EXPLODE", 99, None])
def test_unrecognised_intent_type_normalizes_to_none(bogus):
    assert PlatformDegradeController._normalize_intent_type(bogus) is None


@pytest.mark.xfail(
    strict=True,
    reason="platform_degrade.py:461 returns True for an intent type it cannot classify, so an unknown type that "
    "opens risk passes the reduce-only gate instead of failing closed",
)
@pytest.mark.parametrize("bogus", ["EXPLODE", 99])
def test_unrecognised_risk_opening_intent_is_rejected_while_reduce_only(monkeypatch, bogus):
    ctrl = controller(monkeypatch)
    ctrl.enter_reduce_only(reason=MANUAL_REASON)

    assert ctrl.allow_intent(intent_type=bogus, opens_risk=True) is False


def test_reference_positions_prefer_the_broker_quantity_and_fall_back_to_local(monkeypatch):
    ctrl = controller(monkeypatch)

    ctrl.update_reference_positions(local_map={"A": 2, "B": -1, "C": 0}, broker_map={"A": 3, "B": 0, "D": -4})

    assert {s: ctrl.reference_net_qty(s) for s in ("A", "B", "C", "D")} == {"A": 3, "B": -1, "C": 0, "D": -4}
    assert ctrl.reference_net_qty("missing") is None


def test_close_reservations_survive_an_update_only_for_symbols_still_present(monkeypatch):
    ctrl = controller(monkeypatch)
    ctrl.update_reference_positions(local_map={}, broker_map={"A": 5, "B": 5})
    ctrl.reserve_reference_close(symbol="A", qty=2)
    ctrl.reserve_reference_close(symbol="B", qty=3)

    ctrl.update_reference_positions(local_map={}, broker_map={"A": 5})

    assert ctrl.reference_available_net_qty("A") == 3
    assert ctrl.reference_available_net_qty("B") is None
    assert ctrl._reference_close_reservations == {"A": 2}


@pytest.mark.parametrize(
    ("reference", "reserved", "expected"),
    [
        pytest.param(5, 2, 3, id="long-partly-reserved"),
        pytest.param(5, 9, 0, id="long-over-reserved"),
        pytest.param(-5, 2, -3, id="short-partly-reserved"),
        pytest.param(-5, 9, 0, id="short-over-reserved"),
        pytest.param(0, 3, 0, id="flat"),
    ],
)
def test_available_quantity_subtracts_reserved_closes_and_never_flips_sign(monkeypatch, reference, reserved, expected):
    ctrl = controller(monkeypatch)
    ctrl.update_reference_positions(local_map={}, broker_map={"A": reference})
    ctrl.reserve_reference_close(symbol="A", qty=reserved)

    assert ctrl.reference_available_net_qty("A") == expected


@pytest.mark.parametrize(
    ("symbol", "qty"),
    [
        pytest.param("A", 0, id="zero"),
        pytest.param("A", -3, id="negative"),
        pytest.param("ghost", 3, id="unknown-symbol"),
    ],
)
def test_reserve_reference_close_ignores_non_positive_or_unknown_requests(monkeypatch, symbol, qty):
    ctrl = controller(monkeypatch)
    ctrl.update_reference_positions(local_map={}, broker_map={"A": 5})

    ctrl.reserve_reference_close(symbol=symbol, qty=qty)

    assert ctrl._reference_close_reservations == {}


def test_reserve_reference_close_accumulates(monkeypatch):
    ctrl = controller(monkeypatch)
    ctrl.update_reference_positions(local_map={}, broker_map={"A": 5})

    ctrl.reserve_reference_close(symbol="A", qty=1)
    ctrl.reserve_reference_close(symbol="A", qty=2)

    assert ctrl._reference_close_reservations == {"A": 3}


@pytest.fixture
def isolated_singleton(monkeypatch):
    pd.reset_shared_platform_degrade_controller()
    monkeypatch.setattr(pd, "_restore_manual_rearm_state", lambda built: None)
    yield
    pd.reset_shared_platform_degrade_controller()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [pytest.param("not-a-number", 60, id="garbage-falls-back"), pytest.param("7", 7, id="valid")],
)
def test_singleton_cooldown_env_falls_back_to_sixty_on_garbage(monkeypatch, isolated_singleton, raw, expected):
    monkeypatch.setenv("HFT_PLATFORM_AUTO_RECOVERY_COOLDOWN_S", raw)

    built = pd.get_shared_platform_degrade_controller()

    assert built._auto_recovery_cooldown_s == expected


def test_restore_failure_is_logged_and_never_raised(monkeypatch):
    class ExplodingGate:
        def __init__(self) -> None:
            raise OSError("state file unreadable")

    monkeypatch.setattr("hft_platform.ops.manual_rearm.ManualRearmGate", ExplodingGate)
    ctrl = controller(monkeypatch)

    with capture_logs() as logs:
        pd._restore_manual_rearm_state(ctrl)

    assert ctrl.reduce_only_active is False
    failures = [entry for entry in logs if entry["event"] == "platform_rearm_state_restore_failed"]
    assert len(failures) == 1
    assert failures[0]["error"] == "state file unreadable"
