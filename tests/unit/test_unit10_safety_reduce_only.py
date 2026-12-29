"""Platform reduce-only: what closes a position, what is written down, and when recovery may end it."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from hft_platform.contracts.strategy import IntentType
from hft_platform.ops.autonomy import AutonomyMode
from hft_platform.ops.platform_degrade import PlatformDegradeController

AUTO = "redis_unhealthy"
MANUAL = "recorder_data_loss"
SECOND = 1_000_000_000


@pytest.fixture(params=["sync", "async"])
def desk(request):
    return Desk(asynchronous=request.param == "async")


class Desk:
    """One controller driven through its sync or its async methods, with recorded writes."""

    def __init__(self, *, asynchronous: bool, auto_recovery_enabled: bool = True) -> None:
        self._suffix = "_async" if asynchronous else ""
        self.metrics = MagicMock()
        self.writer = MagicMock()
        self.controller = PlatformDegradeController(
            metrics=self.metrics,
            evidence_writer=self.writer,
            auto_recovery_enabled=auto_recovery_enabled,
            auto_recovery_cooldown_s=60,
        )

    def __call__(self, name: str, **kwargs):
        result = getattr(self.controller, name + self._suffix)(**kwargs)
        return asyncio.run(result) if self._suffix else result

    def recover(self, now_s: int, *reasons: str) -> bool:
        return self("check_auto_recovery", current_reasons=list(reasons), now_ns=now_s * SECOND)

    def writes(self) -> list[tuple[str, bool]]:
        calls = self.writer.record_transition.call_args_list
        return [(call.kwargs["mode"], call.kwargs["manual_rearm_required"]) for call in calls]

    def transitions(self) -> int:
        return self.metrics.autonomy_transitions_total.labels.call_count


REDUCE_ONLY = AutonomyMode.PLATFORM_REDUCE_ONLY.value
NORMAL = AutonomyMode.NORMAL.value


def test_entry_and_exit_are_returned_counted_and_written(desk) -> None:
    entered = desk("enter_reduce_only", reason=MANUAL)
    assert (entered.from_mode, entered.to_mode) == (AutonomyMode.NORMAL, AutonomyMode.PLATFORM_REDUCE_ONLY)
    left = desk("exit_reduce_only", reason="operator")
    assert (left.from_mode, left.to_mode) == (AutonomyMode.PLATFORM_REDUCE_ONLY, AutonomyMode.NORMAL)
    assert desk.writes() == [(REDUCE_ONLY, True), (NORMAL, False)]
    assert desk.transitions() == 2


def test_a_manual_reason_on_top_of_an_automatic_one_is_a_transition_within_reduce_only(desk) -> None:
    desk("enter_reduce_only", reason=AUTO)
    escalated = desk("enter_reduce_only", reason=MANUAL)
    assert escalated.from_mode is AutonomyMode.PLATFORM_REDUCE_ONLY
    assert desk.writes() == [(REDUCE_ONLY, False), (REDUCE_ONLY, True)]


def test_leaving_reduce_only_twice_changes_and_writes_nothing(desk) -> None:
    assert desk("exit_reduce_only", reason="again").reason == "again"
    assert desk.writes() == []
    assert desk.transitions() == 0


def test_an_operator_clear_is_written(desk) -> None:
    desk("enter_reduce_only", reason=MANUAL)
    assert desk("force_clear").to_mode is AutonomyMode.NORMAL
    assert desk.writes()[-1] == (NORMAL, False)


def test_an_operator_clear_relatches_and_writes_a_reason_still_firing() -> None:
    desk = Desk(asynchronous=True)
    desk("enter_reduce_only", reason=MANUAL)
    desk("force_clear", current_reasons=[MANUAL])
    assert desk.controller.reduce_only_active
    assert desk.writes() == [(REDUCE_ONLY, True), (NORMAL, False), (REDUCE_ONLY, True)]


def test_recovery_waits_the_whole_cooldown_and_is_written(desk) -> None:
    desk("enter_reduce_only", reason=AUTO)
    assert desk.recover(100, AUTO) is False
    assert desk.recover(200) is False
    assert desk.recover(259) is False
    assert desk.controller.reduce_only_active
    assert desk.recover(260) is True
    assert not desk.controller.reduce_only_active
    assert desk.writes() == [(REDUCE_ONLY, False), (NORMAL, False)]


@pytest.mark.parametrize("ending", ["recovered", "cleared", "left"])
def test_a_new_episode_starts_a_new_cooldown(desk, ending) -> None:
    desk("enter_reduce_only", reason=MANUAL if ending == "left" else AUTO)
    desk.recover(100)
    if ending == "recovered":
        assert desk.recover(160) is True
    else:
        desk("force_clear" if ending == "cleared" else "exit_reduce_only", reason="operator")
    desk("enter_reduce_only", reason=AUTO)
    assert desk.recover(1_000) is False
    assert desk.controller.reduce_only_active


def test_a_reason_that_fires_again_restarts_the_cooldown(desk) -> None:
    desk("enter_reduce_only", reason=AUTO)
    desk.recover(100)
    assert desk.recover(150, AUTO) is False
    assert desk.recover(170) is False
    assert desk.recover(229) is False
    assert desk.recover(230) is True


@pytest.mark.parametrize("asynchronous", [False, True])
def test_recovery_does_nothing_when_it_is_off_or_not_needed(asynchronous) -> None:
    off = Desk(asynchronous=asynchronous, auto_recovery_enabled=False)
    off("enter_reduce_only", reason=AUTO)
    assert off.recover(100) is False
    assert off.recover(1_000) is False
    assert off.controller.reduce_only_active
    healthy = Desk(asynchronous=asynchronous)
    assert healthy.recover(100) is False
    assert healthy.recover(1_000) is False
    assert healthy.writes() == []


def test_closing_is_allowed_in_reduce_only() -> None:
    controller = Desk(asynchronous=False).controller
    controller.enter_reduce_only(reason=MANUAL)
    assert controller.allow_close() is True


@pytest.mark.parametrize("opening", [IntentType.NEW, int(IntentType.NEW), "NEW"])
@pytest.mark.parametrize("leaving", [IntentType.CANCEL, int(IntentType.CANCEL), "FORCE_FLAT"])
def test_intent_types_are_read_from_enum_int_and_name(opening, leaving) -> None:
    controller = Desk(asynchronous=False).controller
    controller.enter_reduce_only(reason=MANUAL)
    assert controller.allow_intent(intent_type=opening, opens_risk=True) is False
    assert controller.allow_intent(intent_type=opening, opens_risk=False) is True
    assert controller.allow_intent(intent_type=leaving, opens_risk=True) is True


def _positions(local: dict[str, int], broker: dict[str, int]) -> PlatformDegradeController:
    controller = Desk(asynchronous=False).controller
    controller.update_reference_positions(local_map=local, broker_map=broker)
    return controller


def test_the_broker_position_is_the_reference_unless_it_is_flat() -> None:
    controller = _positions({"A": 3, "B": 2, "L": -1}, {"A": -1, "B": 0, "R": 4})
    assert {s: controller.reference_net_qty(s) for s in "ABLR"} == {"A": -1, "B": 2, "L": -1, "R": 4}
    assert controller.reference_net_qty("unknown") is None
    assert controller.reference_net_qty_after_fills("unknown", 0) is None


def test_a_symbol_flat_on_both_sides_has_nothing_to_close() -> None:
    controller = _positions({"A": 0}, {"A": 0, "B": 0})
    assert controller.reference_net_qty("A") == 0
    assert controller.reference_net_qty("B") == 0
    for local_net in (-1, 0, 1):
        assert controller.reference_net_qty_after_fills("A", local_net) == 0


@pytest.mark.parametrize("sign", [1, -1])
def test_fills_since_the_sample_only_shrink_the_reference_toward_flat(sign) -> None:
    controller = _positions({}, {"A": 3 * sign, "one": sign})
    after = controller.reference_net_qty_after_fills
    assert after("A", 0) == 3 * sign
    assert after("one", 0) == sign
    assert after("one", -sign) == 0
    assert [after("A", -filled * sign) for filled in (1, 2, 3, 5)] == [2 * sign, sign, 0, 0]
    assert after("A", 2 * sign) == 3 * sign


@pytest.mark.parametrize("sign", [1, -1])
def test_fills_are_counted_from_the_book_read_before_the_broker_was_asked(sign) -> None:
    controller = Desk(asynchronous=False).controller
    controller.update_reference_positions(local_map={"A": 3 * sign}, broker_map={"A": 3 * sign})
    assert controller.reference_net_qty_after_fills("A", 2 * sign) == 2 * sign
    controller.update_reference_positions(
        local_map={"A": 2 * sign}, broker_map={"A": 3 * sign}, local_before={"A": 3 * sign}
    )
    assert controller.reference_net_qty_after_fills("A", 2 * sign) == 2 * sign
    controller.update_reference_positions(local_map={"A": 2 * sign}, broker_map={"A": 2 * sign})
    assert controller.reference_net_qty_after_fills("A", 2 * sign) == 2 * sign


def test_an_intent_type_that_cannot_be_read_is_refused_in_reduce_only() -> None:
    controller = Desk(asynchronous=False).controller
    assert controller.allow_intent(intent_type="nonsense", opens_risk=False) is True
    controller.enter_reduce_only(reason=MANUAL)
    assert controller.allow_intent(intent_type="nonsense", opens_risk=False) is False


def test_an_operator_reason_never_recovers_by_itself(desk) -> None:
    desk("enter_reduce_only", reason=MANUAL)
    assert desk.recover(100) is False
    assert desk.recover(1_000) is False
    assert desk.controller.reduce_only_active
