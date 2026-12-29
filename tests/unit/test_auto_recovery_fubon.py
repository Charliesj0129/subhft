"""Automatic restart recovery on a Fubon client: rearm on a clean book, stay in HALT when it cannot tell.

The client is the real ``FubonClientFacade`` with the real order and account gateways over the autospec'd
SDK stand-in (fubon_mock_helper); only the broker's order book is scripted. Time is simulated by the
coordinator's own sleeps, and nothing connects to a broker.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from tests.unit.fubon_mock_helper import (
    FutOptMarketType,
    fail,
    install_fubon_neo_mock,
    make_account,
    make_fubon_sdk_mock,
    ok,
)
from tests.unit.test_auto_recovery import FakeTime, _coordinator, _held, approve_broker_book

install_fubon_neo_mock()

from hft_platform.contracts.strategy import StormGuardState
from hft_platform.execution.auto_recovery import (
    RESULT_ARMED,
    RESULT_BROKER_QUERY_FAILED,
    RESULT_NOT_QUIESCENT,
    AutoRecoveryCoordinator,
)
from hft_platform.execution.positions import PositionStore
from hft_platform.feed_adapter.fubon.account_gateway import FubonAccountGateway
from hft_platform.feed_adapter.fubon.facade import FubonClientFacade
from hft_platform.feed_adapter.fubon.order_gateway import FubonOrderGateway
from hft_platform.risk.storm_guard import StormGuard


def _row(order_no: str, status: int, *, filled_lot: int = 0, user_def: str = "A1B2C3") -> SimpleNamespace:
    return SimpleNamespace(
        order_no=order_no,
        seq_no=f"seq{order_no}",
        status=status,
        lot=2,
        after_lot=2,
        filled_lot=filled_lot,
        after_price=19900.0,
        user_def=user_def,
        date="2026/12/08",
        last_time="13:39:05",
        symbol="FITX",
        expiry_date="202612",
    )


class _Pyo3Side:
    """A fubon_neo BSAction stand-in: no .name, str() is "BSAction.Buy"."""

    def __init__(self, member: str) -> None:
        self._text = f"BSAction.{member}"

    def __str__(self) -> str:
        return self._text


def _position_row(product: str, side: str, lots: int, price: float = 20000.0) -> SimpleNamespace:
    return SimpleNamespace(
        symbol=product,
        expiry_date="202612",
        buy_sell=_Pyo3Side(side),
        price=price,
        orig_lots=lots,
        tradable_lot=lots,
        is_spread=False,
        position_kind=1,
    )


class _Book:
    """The broker's order book as the SDK reports it: every order of the day, its status updated in place."""

    def __init__(self, sdk: MagicMock, rows: list[SimpleNamespace]) -> None:
        self.rows = rows
        self.cancels: list[str] = []
        self.refuse_cancel = False
        sdk.futopt.get_order_results.side_effect = self.get_order_results
        sdk.futopt.cancel_order.side_effect = self.cancel_order

    def get_order_results(self, account: Any, market_type: Any = None) -> Any:
        return ok(list(self.rows) if market_type is FutOptMarketType.Future else [])

    def cancel_order(self, account: Any, order_res: Any, unblock: Any = None) -> Any:
        self.cancels.append(order_res.order_no)
        if self.refuse_cancel:
            return fail("cancel refused")
        order_res.status = 30
        return ok(order_res)


@pytest.fixture()
def guard(monkeypatch: pytest.MonkeyPatch) -> StormGuard:
    monkeypatch.setenv("HFT_STORMGUARD_HALT_COOLDOWN_S", "0")
    monkeypatch.setenv("HFT_STORMGUARD_DE_ESCALATE_N", "1")
    return StormGuard()


@pytest.fixture()
def sdk() -> MagicMock:
    sdk = make_fubon_sdk_mock()
    sdk.futopt_accounting.query_single_position.return_value = ok([])
    return sdk


def _fubon(sdk: MagicMock | None) -> FubonClientFacade:
    facade = FubonClientFacade(symbols_path=None, broker_config=None)
    if sdk is not None:
        account = make_account()
        facade._order_gateway = FubonOrderGateway(sdk, account=account)
        facade._account_gateway = FubonAccountGateway(sdk, account=account)
    return facade


def _recovery(client: Any, guard: StormGuard, fake: FakeTime) -> AutoRecoveryCoordinator:
    return _coordinator(client, PositionStore(), guard, fake)


@pytest.mark.asyncio
async def test_fubon_rearms_when_broker_shows_no_open_orders(sdk: MagicMock, guard: StormGuard) -> None:
    book = _Book(sdk, [])
    coordinator = _recovery(_fubon(sdk), guard, FakeTime())
    assert _held(guard)

    result = await coordinator.run_attempt()

    assert result.armed and result.result == RESULT_ARMED
    assert result.cancels_issued == 0
    assert book.cancels == []
    assert guard.boot_recovery_hold is False
    guard.update()
    assert guard.state == StormGuardState.NORMAL


@pytest.mark.asyncio
async def test_fubon_rearms_when_the_book_holds_only_closed_orders(sdk: MagicMock, guard: StormGuard) -> None:
    book = _Book(sdk, [_row("a", 50, filled_lot=2), _row("b", 30), _row("c", 90)])
    coordinator = _recovery(_fubon(sdk), guard, FakeTime())

    result = await coordinator.run_attempt()

    assert result.armed and result.result == RESULT_ARMED
    assert book.cancels == []


@pytest.mark.asyncio
async def test_fubon_cancels_each_working_order_once_then_rearms(sdk: MagicMock, guard: StormGuard) -> None:
    book = _Book(sdk, [_row("a", 10), _row("b", 10, filled_lot=1), _row("c", 50, filled_lot=2)])
    coordinator = _recovery(_fubon(sdk), guard, FakeTime())

    result = await coordinator.run_attempt()

    assert result.armed and result.result == RESULT_ARMED
    assert result.cancels_issued == 2
    assert sorted(book.cancels) == ["a", "b"]
    assert [r.status for r in book.rows] == [30, 30, 50]


@pytest.mark.asyncio
async def test_fubon_stays_halt_when_the_order_listing_fails(sdk: MagicMock, guard: StormGuard) -> None:
    sdk.futopt.get_order_results.return_value = fail("session expired")
    coordinator = _recovery(_fubon(sdk), guard, FakeTime())

    result = await coordinator.run_attempt()

    assert result.armed is False
    assert result.result == RESULT_BROKER_QUERY_FAILED
    assert _held(guard)
    sdk.futopt.cancel_order.assert_not_called()


@pytest.mark.asyncio
async def test_fubon_stays_halt_when_one_market_cannot_be_listed(sdk: MagicMock, guard: StormGuard) -> None:
    def answer(account: Any, market_type: Any = None) -> Any:
        return fail("no options permission") if market_type is FutOptMarketType.OptionNight else ok([])

    sdk.futopt.get_order_results.side_effect = answer
    coordinator = _recovery(_fubon(sdk), guard, FakeTime())

    result = await coordinator.run_attempt()

    assert result.result == RESULT_BROKER_QUERY_FAILED
    assert _held(guard)


@pytest.mark.asyncio
async def test_fubon_stays_halt_when_a_working_order_cannot_be_cancelled(sdk: MagicMock, guard: StormGuard) -> None:
    book = _Book(sdk, [_row("a", 10)])
    book.refuse_cancel = True
    coordinator = _recovery(_fubon(sdk), guard, FakeTime())

    result = await coordinator.run_attempt()

    assert result.armed is False
    assert result.result == RESULT_NOT_QUIESCENT
    assert book.cancels == ["a"]
    assert _held(guard)


@pytest.mark.asyncio
async def test_fubon_stays_halt_on_an_order_with_an_unknown_status(sdk: MagicMock, guard: StormGuard) -> None:
    book = _Book(sdk, [_row("a", 77)])
    book.refuse_cancel = True
    coordinator = _recovery(_fubon(sdk), guard, FakeTime())

    result = await coordinator.run_attempt()

    assert result.armed is False
    assert result.result == RESULT_NOT_QUIESCENT
    assert _held(guard)


@pytest.mark.asyncio
async def test_fubon_without_an_sdk_session_stays_halt_under_live(guard: StormGuard) -> None:
    coordinator = _recovery(_fubon(None), guard, FakeTime())

    result = await coordinator.run_attempt()

    assert result.armed is False
    assert result.result == RESULT_BROKER_QUERY_FAILED
    assert _held(guard)


@pytest.mark.asyncio
async def test_fubon_run_keeps_retrying_after_a_failed_listing_then_rearms(sdk: MagicMock, guard: StormGuard) -> None:
    calls = {"n": 0}

    def answer(account: Any, market_type: Any = None) -> Any:
        calls["n"] += 1
        return fail("gateway timeout") if calls["n"] <= 2 else ok([])

    sdk.futopt.get_order_results.side_effect = answer
    fake = FakeTime()
    coordinator = _recovery(_fubon(sdk), guard, fake)

    result = await coordinator.run()

    assert result.armed and result.result == RESULT_ARMED
    assert coordinator.attempts == 3
    assert fake.sleeps[:2] == [1.0, 2.0]
    assert guard.boot_recovery_hold is False


@pytest.mark.asyncio
async def test_fubon_non_flat_account_rearms_once_its_positions_are_approved(sdk: MagicMock, guard: StormGuard) -> None:
    approve_broker_book(("MXFL6", 0, -3), ("TXFL6", 0, 1))
    _Book(sdk, [])
    sdk.futopt_accounting.query_single_position.return_value = ok(
        [_position_row("FITX", "Buy", 2), _position_row("FITX", "Sell", 1), _position_row("FIMTX", "Sell", 3)]
    )
    store = PositionStore()
    coordinator = _coordinator(_fubon(sdk), store, guard, FakeTime())
    assert _held(guard)

    result = await coordinator.run_attempt()

    assert result.armed and result.result == RESULT_ARMED
    assert store.net_qty_for_symbol("TXFL6") == 1
    assert store.net_qty_for_symbol("MXFL6") == -3
    assert {c["symbol"] for c in result.corrections} == {"TXFL6", "MXFL6"}
    assert guard.boot_recovery_hold is False
    guard.update()
    assert guard.state == StormGuardState.NORMAL


@pytest.mark.asyncio
async def test_approved_fubon_positions_replace_a_stale_local_lot(sdk: MagicMock, guard: StormGuard) -> None:
    approve_broker_book(("MXFL6", 1, 0), ("TXFL6", 0, 2))
    _Book(sdk, [])
    sdk.futopt_accounting.query_single_position.return_value = ok([_position_row("FITX", "Buy", 2)])
    store = PositionStore()
    store.load_recovery("ACC", "MXFL6", net_qty=1, avg_price_scaled=200_000_000, strategy_id="r47")
    coordinator = _coordinator(_fubon(sdk), store, guard, FakeTime())

    result = await coordinator.run_attempt()

    assert result.armed and result.result == RESULT_ARMED
    assert store.net_qty_for_symbol("TXFL6") == 2
    assert store.net_qty_for_symbol("MXFL6") == 0


@pytest.mark.asyncio
async def test_fubon_stays_halt_when_a_position_row_has_an_unknown_direction(sdk: MagicMock, guard: StormGuard) -> None:
    _Book(sdk, [])
    sdk.futopt_accounting.query_single_position.return_value = ok([_position_row("FITX", "FdayTrade", 1)])
    store = PositionStore()
    coordinator = _coordinator(_fubon(sdk), store, guard, FakeTime())

    result = await coordinator.run_attempt()

    assert result.armed is False
    assert result.result == RESULT_BROKER_QUERY_FAILED
    assert _held(guard)
    assert store.net_qty_for_symbol("TXFL6") == 0


@pytest.mark.asyncio
async def test_fubon_stays_halt_when_a_position_product_cannot_be_converted(sdk: MagicMock, guard: StormGuard) -> None:
    _Book(sdk, [])
    sdk.futopt_accounting.query_single_position.return_value = ok([_position_row("TMF", "Buy", 1)])
    coordinator = _coordinator(_fubon(sdk), PositionStore(), guard, FakeTime())

    result = await coordinator.run_attempt()

    assert result.armed is False
    assert result.result == RESULT_BROKER_QUERY_FAILED
    assert _held(guard)


@pytest.mark.asyncio
async def test_fubon_stays_halt_when_the_position_query_fails(sdk: MagicMock, guard: StormGuard) -> None:
    _Book(sdk, [])
    sdk.futopt_accounting.query_single_position.return_value = fail("session expired")
    coordinator = _coordinator(_fubon(sdk), PositionStore(), guard, FakeTime())

    result = await coordinator.run_attempt()

    assert result.armed is False
    assert result.result == RESULT_BROKER_QUERY_FAILED
    assert _held(guard)
