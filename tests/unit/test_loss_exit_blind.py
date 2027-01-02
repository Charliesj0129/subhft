"""A position whose 5,000 NTD stop cannot read a price must be named: nothing else says it is unprotected."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from hft_platform.observability.metrics import MetricsRegistry
from hft_platform.risk import loss_exit
from hft_platform.risk.loss_exit import LossExitController, OpenPosition

SECOND = 1_000_000_000
SCALE = 10_000
START = 1_800_000_000 * SECOND
BOOK = (45_000 * SCALE, 45_001 * SCALE)
LIMIT = 5_000 * SCALE


@pytest.fixture(autouse=True)
def _gauge_without_samples() -> Iterator[None]:
    """The registry is shared by the whole test process."""
    gauge = MetricsRegistry.get().position_loss_exit_blind_seconds
    gauge.clear()
    yield
    gauge.clear()


def _plan(ctrl: LossExitController, second: int, book: tuple[int, int] | None, **changes: Any) -> list[Any]:
    options: dict[str, Any] = {
        "now_ns": START + second * SECOND,
        "positions": [OpenPosition("S", "TMFA7", 1, 45_000 * SCALE)],
        "daily_halt": False,
        "position_loss_limit_scaled": LIMIT,
        "expiry_enabled": False,
        "l1": lambda _symbol: book,
        "multiplier": lambda _symbol: 10,
        "tick_size": lambda _symbol: SCALE,
    }
    return ctrl.plan(**{**options, **changes})


def _blind_seconds() -> dict[tuple[str, str], float]:
    samples = MetricsRegistry.get().position_loss_exit_blind_seconds.collect()[0].samples
    return {(sample.labels["strategy"], sample.labels["symbol"]): sample.value for sample in samples}


def _warnings(logs: list[dict[str, Any]]) -> list[tuple[str, int]]:
    return [(e["reason"], e["blind_s"]) for e in logs if e["event"] == "position_loss_exit_blind"]


@pytest.mark.parametrize("book", [None, (0, 45_001 * SCALE), (45_000 * SCALE, 0)])
def test_a_position_without_a_price_is_named_with_how_long(module_log_sink, book) -> None:
    logs = module_log_sink(loss_exit)
    ctrl = LossExitController()

    assert [_plan(ctrl, second, book) for second in range(5)] == [[]] * 5

    assert _warnings(logs) == [("no_price", 0)]
    assert [e for e in logs if e["event"] == "position_loss_exit_blind"][0]["symbol"] == "TMFA7"
    assert _blind_seconds() == {("S", "TMFA7"): 4}


def test_the_warning_repeats_every_ten_minutes_and_the_end_is_told(module_log_sink) -> None:
    logs = module_log_sink(loss_exit)
    ctrl = LossExitController()

    for second in range(1_300):
        _plan(ctrl, second, None)
    assert _warnings(logs) == [("no_price", 0), ("no_price", 600), ("no_price", 1_200)]

    _plan(ctrl, 1_300, BOOK)
    assert [e["blind_s"] for e in logs if e["event"] == "position_loss_exit_sees_again"] == [1_300]
    assert MetricsRegistry.get().position_loss_exit_blind_seconds.collect()[0].samples == []


def test_a_price_that_comes_and_goes_every_second_does_not_flood_the_log(module_log_sink) -> None:
    logs = module_log_sink(loss_exit)
    ctrl = LossExitController()

    for second in range(1_202):
        _plan(ctrl, second, BOOK if second % 2 else None)

    told = [e for e in logs if e["event"] == "position_loss_exit_blind"]
    assert [(e["blind_s"], e["periods"]) for e in told] == [(0, 1), (0, 300), (0, 300)]
    assert len([e for e in logs if e["event"] == "position_loss_exit_sees_again"]) == len(told)


def test_a_lasting_loss_of_price_after_flapping_is_still_told(module_log_sink) -> None:
    logs = module_log_sink(loss_exit)
    ctrl = LossExitController()
    for second in range(700):
        _plan(ctrl, second, BOOK if second == 1 else None)
    assert _warnings(logs) == [("no_price", 0), ("no_price", 598)]
    assert _blind_seconds() == {("S", "TMFA7"): 697}


def test_an_unknown_entry_price_is_also_unprotected(module_log_sink) -> None:
    logs = module_log_sink(loss_exit)
    _plan(LossExitController(), 0, BOOK, positions=[OpenPosition("S", "TMFA7", 1, -1)])
    assert _warnings(logs) == [("no_entry_price", 0)]


@pytest.mark.parametrize(
    "changes",
    [
        {"positions": []},
        {"positions": [OpenPosition("S", "TMFA7", 1, 45_000), OpenPosition("T", "TMFA7", -1, 45_000)]},
        {"position_loss_limit_scaled": 0},
    ],
)
def test_a_flat_book_or_a_switched_off_stop_is_not_blind(module_log_sink, changes) -> None:
    logs = module_log_sink(loss_exit)
    ctrl = LossExitController()
    _plan(ctrl, 0, None)
    _plan(ctrl, 1, None, **changes)
    assert len(_warnings(logs)) == 1
    assert _blind_seconds() == {}


def test_saying_so_changes_no_exit() -> None:
    ctrl = LossExitController()
    _plan(ctrl, 0, None)
    exits = _plan(ctrl, 1, (44_000 * SCALE, 44_001 * SCALE))
    assert [(intent.symbol, intent.qty) for intent in exits] == [("TMFA7", 1)]


def test_switching_the_exit_off_clears_the_gauge() -> None:
    ctrl = LossExitController()
    _plan(ctrl, 0, None)
    ctrl.forget_blind()
    assert _blind_seconds() == {}
