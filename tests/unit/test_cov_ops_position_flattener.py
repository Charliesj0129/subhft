"""Coverage tests for hft_platform.ops.position_flattener edge paths."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from hft_platform.contracts.strategy import IntentType, Side
from hft_platform.ops import position_flattener as pf
from hft_platform.ops.position_flattener import PositionFlattener


class _Store:
    def __init__(self, positions: dict[str, int]) -> None:
        self._positions = positions

    def get_open_positions(self) -> dict[str, int]:
        return dict(self._positions)


class _Adapter:
    def __init__(self, fail_symbols: set[str] | None = None) -> None:
        self.submitted: list[Any] = []
        self.attempts: list[str] = []
        self.cancelled: list[Any] = []
        self._fail = fail_symbols or set()

    async def cancel_all_for_symbols(self, symbols: list[str] | None) -> None:
        self.cancelled.append(symbols)

    async def submit_intent(self, intent: Any) -> None:
        self.attempts.append(intent.symbol)
        if intent.symbol in self._fail:
            raise RuntimeError("rejected")
        self.submitted.append(intent)


@pytest.fixture(autouse=True)
def no_cancel_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _instant(_delay: float) -> None:
        return None

    monkeypatch.setattr(pf.asyncio, "sleep", _instant)


@pytest.mark.asyncio
async def test_flatten_strategy_with_no_open_positions_submits_nothing() -> None:
    adapter = _Adapter()
    flattener = PositionFlattener(_Store({"A": 0}), adapter)

    result = await flattener.flatten_strategy("alpha")

    assert (result.submitted, result.partially_closed, result.failed, result.failed_symbols) == (0, 0, 0, [])
    assert adapter.submitted == []
    assert adapter.cancelled == [None], "an order may rest on a symbol that holds nothing"


@pytest.mark.asyncio
async def test_flatten_strategy_closes_every_open_position_with_force_flat_intents() -> None:
    adapter = _Adapter()
    flattener = PositionFlattener(_Store({"A": 3, "B": -2}), adapter)

    result = await flattener.flatten_strategy("alpha")

    assert result.submitted == 2
    assert adapter.cancelled == [None]
    by_symbol = {i.symbol: i for i in adapter.submitted}
    assert (by_symbol["A"].side, by_symbol["A"].qty) == (Side.SELL, 3)
    assert (by_symbol["B"].side, by_symbol["B"].qty) == (Side.BUY, 2)
    assert all(i.intent_type is IntentType.FORCE_FLAT and i.price == 0 for i in adapter.submitted)


@pytest.mark.asyncio
async def test_a_track_ends_orders_on_all_its_symbols_and_closes_only_what_it_holds() -> None:
    adapter = _Adapter()
    flattener = PositionFlattener(_Store({"REAL": 1, "OTHER": 1}), adapter)

    result = await flattener.flatten_track("track", ["GHOST", "REAL"])

    assert result.submitted == 1
    assert adapter.cancelled == [["GHOST", "REAL"]]
    assert adapter.attempts == ["REAL"]


@pytest.mark.asyncio
async def test_positions_are_read_again_after_the_orders_ended() -> None:
    store = _Store({"FILLED": 1, "GREW": 1})

    class _FillsWhileCancelling(_Adapter):
        async def cancel_all_for_symbols(self, symbols: list[str] | None) -> int:
            store._positions = {"GREW": 2, "OPENED": -1}
            return 0

    adapter = _FillsWhileCancelling()
    result = await PositionFlattener(store, adapter).flatten_all()

    assert (result.submitted, result.failed) == (3, 0)
    assert {(i.symbol, i.side, i.qty) for i in adapter.submitted} == {("GREW", Side.SELL, 2), ("OPENED", Side.BUY, 1)}


@pytest.mark.asyncio
async def test_an_order_that_would_not_end_makes_the_flatten_fail_beside_the_closes() -> None:
    class _OneStays(_Adapter):
        async def cancel_all_for_symbols(self, symbols: list[str] | None) -> int:
            return 1

    adapter = _OneStays()
    result = await PositionFlattener(_Store({"A": 1}), adapter).flatten_all()

    assert (result.submitted, result.failed, result.failed_symbols) == (1, 1, ["RESTING_ORDERS"])
    assert "RESTING_ORDERS" in str(pf.flatten_error(result))
    assert pf.flatten_error(pf.FlattenResult(submitted=2)) is None


@pytest.mark.asyncio
async def test_failed_submit_is_retried_once_and_counts_as_partial_when_retry_succeeds() -> None:
    class _FlakyAdapter(_Adapter):
        async def submit_intent(self, intent: Any) -> None:
            self.attempts.append(intent.symbol)
            if len(self.attempts) == 1:
                raise RuntimeError("transient")
            self.submitted.append(intent)

    adapter = _FlakyAdapter()
    flattener = PositionFlattener(_Store({"A": 1}), adapter)

    result = await flattener.flatten_all()

    assert (result.submitted, result.partially_closed, result.failed) == (0, 1, 0)
    assert adapter.attempts == ["A", "A"]
    assert len(adapter.submitted) == 1


@pytest.mark.asyncio
async def test_symbol_that_fails_twice_is_reported_failed_by_name() -> None:
    adapter = _Adapter(fail_symbols={"A"})
    flattener = PositionFlattener(_Store({"A": 1, "B": 1}), adapter)

    result = await flattener.flatten_all()

    assert result.failed == 1
    assert result.failed_symbols == ["A"]
    assert result.submitted == 1


@pytest.mark.asyncio
async def test_deadline_while_cancelling_sends_no_order_and_fails_every_symbol() -> None:
    hang = asyncio.Event()

    class _CancelHangs(_Adapter):
        async def cancel_all_for_symbols(self, symbols: list[str]) -> None:
            await hang.wait()

    adapter = _CancelHangs()
    flattener = PositionFlattener(_Store({"A": 1, "B": 1, "C": 1}), adapter, flatten_deadline_s=0)

    result = await flattener.flatten_all()

    assert result.submitted == 0
    assert result.failed == 3
    assert adapter.attempts == []


@pytest.mark.asyncio
async def test_deadline_while_submitting_keeps_earlier_submissions_and_fails_the_rest() -> None:
    hang = asyncio.Event()

    class _SecondHangs(_Adapter):
        async def submit_intent(self, intent: Any) -> None:
            if intent.symbol == "B":
                await hang.wait()
            await super().submit_intent(intent)

    adapter = _SecondHangs()
    flattener = PositionFlattener(_Store({"A": 1, "B": 1, "C": 1}), adapter, flatten_deadline_s=0)

    result = await flattener.flatten_all()

    assert [i.symbol for i in adapter.submitted] == ["A"]
    assert result.submitted == 1
    assert result.failed == 2


@pytest.mark.asyncio
async def test_cancel_pending_is_skipped_when_the_adapter_has_no_cancel_support() -> None:
    submitted: list[Any] = []

    async def submit_intent(intent: Any) -> None:
        submitted.append(intent)

    adapter = SimpleNamespace(submit_intent=submit_intent)
    flattener = PositionFlattener(_Store({"A": 1}), adapter)

    result = await flattener.flatten_all()

    assert result.submitted == 1
    assert [i.symbol for i in submitted] == ["A"]


@pytest.mark.asyncio
async def test_cancel_all_fallback_is_used_when_symbol_scoped_cancel_is_missing() -> None:
    calls: list[str] = []

    async def cancel_all() -> None:
        calls.append("cancel_all")

    async def submit_intent(intent: Any) -> None:
        calls.append(f"submit:{intent.symbol}")

    adapter = SimpleNamespace(cancel_all=cancel_all, submit_intent=submit_intent)
    flattener = PositionFlattener(_Store({"A": 1}), adapter)

    await flattener.flatten_all()

    assert calls == ["cancel_all", "submit:A"]


@pytest.mark.asyncio
async def test_adapter_without_submit_intent_fails_every_symbol_closed() -> None:
    flattener = PositionFlattener(_Store({"A": 1, "B": -1}), SimpleNamespace())

    result = await flattener.flatten_all()

    assert result.submitted == 0
    assert result.failed == 2
    assert result.failed_symbols == ["A", "B"]


@pytest.mark.asyncio
async def test_symbol_whose_intent_cannot_be_built_is_reported_failed_not_partially_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = _Adapter()
    flattener = PositionFlattener(_Store({"A": 1}), adapter)

    def broken_clock() -> int:
        raise RuntimeError("clock unavailable")

    monkeypatch.setattr(pf.timebase, "now_ns", broken_clock)

    result = await flattener.flatten_all()

    assert adapter.submitted == []
    assert result.partially_closed == 0
    assert result.failed == 1
    assert result.failed_symbols == ["A"]
