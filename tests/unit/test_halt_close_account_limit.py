"""Under HALT a close fits the smaller of what its strategy and what the account can still close.

Strategy A holds +2 and strategy B -1, so the account is at +1. Both of A's closing
sells fit A's own position; sent together they leave the account at -1.
"""

from __future__ import annotations

import asyncio
import dataclasses
import random
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hft_platform.contracts.constants import PLATFORM_EXIT_INTENT_ID_BASE
from hft_platform.contracts.strategy import TIF, IntentType, OrderCommand, OrderIntent, Side, StormGuardState
from hft_platform.order.adapter import OrderAdapter
from hft_platform.risk import admission as adm
from hft_platform.risk.storm_guard import StormGuard

SYMBOL = "TMFR1"
SCALE = 10_000


def _cmd(number: int, strategy: str, side: Side, qty: int = 1, kind: IntentType = IntentType.NEW) -> OrderCommand:
    intent = OrderIntent(
        number, strategy, SYMBOL, kind, side, 100 * SCALE, qty, TIF.LIMIT, idempotency_key=f"k{number}"
    )
    return OrderCommand(number, intent, 2**62, StormGuardState.NORMAL)


class Book:
    """Settled positions per strategy."""

    def __init__(self, **lots: int) -> None:
        self.lots = lots
        self.halted = True

    def net(self) -> int:
        return sum(self.lots.values())


def _shared(book: Book, limit: int = 9) -> adm.SharedAdmission:
    return adm.SharedAdmission(
        account_provider=lambda: "acct",
        position_provider=lambda _symbol, strategy: book.lots.get(strategy, 0),
        limit_provider=lambda _strategy: limit,
        reduce_only_provider=lambda _strategy: book.halted,
        account_position_provider=lambda _symbol: book.net(),
    )


def test_second_close_of_one_strategy_is_refused_when_the_account_has_one_lot() -> None:
    shared = _shared(Book(A=2, B=-1))
    assert shared.admit(_cmd(1, "A", Side.SELL)) == (True, adm.OK)
    assert shared.admit(_cmd(2, "A", Side.SELL)) == (False, adm.R_PENDING_LIMIT)


def test_closes_of_different_strategies_share_the_account_remainder() -> None:
    shared = _shared(Book(A=2, B=2, C=-3))
    assert shared.admit(_cmd(1, "A", Side.SELL))[0]
    assert shared.admit(_cmd(2, "B", Side.SELL)) == (False, adm.R_PENDING_LIMIT)


def test_an_order_on_the_accounts_opening_side_is_refused_even_if_it_closes_its_strategy() -> None:
    """B's cover would take the account from +1 to +2."""
    assert _shared(Book(A=2, B=-1)).admit(_cmd(1, "B", Side.BUY)) == (False, adm.R_PENDING_LIMIT)


@pytest.mark.parametrize("ended", ["released", "terminal_unfilled"])
def test_the_account_lot_is_free_again_only_once_the_first_close_is_proven_gone(ended: str) -> None:
    shared = _shared(Book(A=2, B=-1))
    first = _cmd(1, "A", Side.SELL)
    assert shared.admit(first)[0]
    if ended == "released":
        assert shared.release(first)
    else:
        shared.mark_sent(1)
        assert not shared.admit(_cmd(2, "A", Side.SELL))[0]
        shared.terminal(1, 0)
    assert shared.admit(_cmd(3, "A", Side.SELL))[0]


def test_revalidation_leaves_out_the_orders_own_reservation_but_sees_a_halt_and_a_moved_account() -> None:
    book = Book(A=2, B=-1)
    book.halted = False
    shared = _shared(book)
    first, second = _cmd(1, "A", Side.SELL), _cmd(2, "A", Side.SELL)
    assert shared.admit(first)[0] and shared.admit(second)[0]
    book.halted = True
    assert shared.revalidate(second) == (False, adm.R_PENDING_LIMIT)
    assert shared.release(second)
    assert shared.revalidate(first) == (True, adm.OK)
    book.lots["B"] = -2
    assert shared.revalidate(first) == (False, adm.R_PENDING_LIMIT)


@pytest.mark.parametrize("answer", [None, True, 1.0, RuntimeError("no book")])
def test_an_unreadable_account_position_refuses_the_close(answer: object) -> None:
    def provider(_symbol: str) -> object:
        if isinstance(answer, Exception):
            raise answer
        return answer

    shared = adm.SharedAdmission(
        lambda: "acct", lambda *_: 2, lambda _s: 9, lambda _s: True, account_position_provider=provider
    )
    assert shared.admit(_cmd(1, "A", Side.SELL)) == (False, adm.R_POSITION_UNAVAILABLE)


def test_outside_halt_the_account_limit_does_not_apply() -> None:
    book = Book(A=2, B=-1)
    book.halted = False
    shared = _shared(book)
    assert [shared.admit(_cmd(n, "A", Side.SELL))[0] for n in (1, 2)] == [True, True]


@pytest.mark.parametrize("seed", range(250))
def test_random_halt_histories_never_cross_flat(seed: int) -> None:
    """Partial fills, cancels and new closes in any order, with every working lot able to fill."""
    choose = random.Random(seed)
    book = Book(**{name: choose.randint(-3, 3) for name in "ABC"})
    start = book.net()
    shared = _shared(book)
    left: dict[int, tuple[str, Side, int]] = {}
    done: dict[int, int] = {}
    for number in range(1, 40):
        step = choose.choice(["send", "send", "fill", "cancel"])
        if step == "send":
            strategy, side, qty = choose.choice("ABC"), choose.choice([Side.BUY, Side.SELL]), choose.randint(1, 2)
            if shared.admit(_cmd(number, strategy, side, qty))[0]:
                shared.mark_sent(number)
                left[number], done[number] = (strategy, side, qty), 0
        elif left:
            order = choose.choice(list(left))
            strategy, side, qty = left[order]
            if step == "fill":
                book.lots[strategy] += 1 if side == Side.BUY else -1
                done[order] += 1
                shared.fill_applied(order, 1)
                left[order] = (strategy, side, qty - 1)
            if step == "cancel" or left[order][2] == 0:
                shared.terminal(order, done[order])
                del left[order]
        sells = sum(qty for _, side, qty in left.values() if side == Side.SELL)
        buys = sum(qty for _, side, qty in left.values() if side == Side.BUY)
        net = book.net()
        assert sells <= max(0, net) and buys <= max(0, -net)
        assert abs(net) <= abs(start) and net * start >= 0


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    config = tmp_path / "order.yaml"
    config.write_text("circuit_breaker:\n  threshold: 5\n", encoding="utf-8")
    monkeypatch.setenv("HFT_ORDER_MODE", "sim")
    monkeypatch.setenv("HFT_ORDER_ID_MAP_PERSIST_PATH", str(tmp_path / "ids.jsonl"))
    with patch("hft_platform.order.adapter.get_dlq", return_value=AsyncMock()):
        client = MagicMock(mode="simulation", activate_ca=False)
        client.get_exchange.return_value = "TAIFEX"
        built = OrderAdapter(str(config), asyncio.Queue(), client)
        built._broker_codec = MagicMock()
        built._metadata = SimpleNamespace(price_scale=lambda _s: SCALE)
        built.price_codec = SimpleNamespace(descale=lambda _s, price: price / SCALE)
        built._call_api = AsyncMock(return_value={"seq_no": "S1"})
        built._reject_before_dispatch = AsyncMock()
        built.running = False
        yield built


def _hold(adapter: OrderAdapter, **lots: int) -> None:
    adapter.position_store = SimpleNamespace(
        positions={s: SimpleNamespace(symbol=SYMBOL, strategy_id=s, net_qty=q) for s, q in lots.items()}
    )


def _halt(adapter: OrderAdapter) -> None:
    guard = StormGuard()
    guard.set_position_provider(
        lambda symbol, strategy: getattr(adapter.position_store.positions.get(strategy), "net_qty", 0)
    )
    guard.trigger_halt("test")
    adapter._storm_guard = guard


def _dispatch(adapter: OrderAdapter, cmd: OrderCommand) -> bool:
    before = adapter._call_api.await_count
    asyncio.run(adapter.execute_with_outcome(cmd))
    return adapter._call_api.await_count > before


def test_adapter_refuses_the_second_close_under_halt_without_a_ledger(adapter) -> None:
    _hold(adapter, A=2, B=-1)
    _halt(adapter)
    assert _dispatch(adapter, _cmd(1, "A", Side.SELL)) is True
    assert _dispatch(adapter, _cmd(2, "A", Side.SELL)) is False
    assert _dispatch(adapter, _cmd(3, "B", Side.BUY)) is False


def test_adapter_holds_a_strategy_to_its_own_lots_as_well(adapter) -> None:
    _hold(adapter, A=1, B=3)
    _halt(adapter)
    assert _dispatch(adapter, _cmd(1, "A", Side.SELL, qty=2)) is False
    assert _dispatch(adapter, _cmd(2, "A", Side.SELL)) is True
    assert _dispatch(adapter, _cmd(3, "A", Side.SELL)) is False
    assert _dispatch(adapter, _cmd(4, "B", Side.SELL, qty=3)) is True


def test_force_flat_sends_only_what_working_closes_leave(adapter) -> None:
    _hold(adapter, A=3)
    _halt(adapter)
    assert _dispatch(adapter, _cmd(1, "A", Side.SELL)) is True
    assert _dispatch(adapter, _cmd(2, "A", Side.SELL, kind=IntentType.FORCE_FLAT)) is True
    assert adapter._call_api.await_args.kwargs["qty"] == 2
    assert _dispatch(adapter, _cmd(3, "A", Side.SELL, kind=IntentType.FORCE_FLAT)) is False
    assert "A:3" not in adapter.live_orders


def test_a_strategy_force_flat_leaves_another_strategys_lots(adapter) -> None:
    _hold(adapter, A=1, B=2)
    _halt(adapter)
    assert _dispatch(adapter, _cmd(1, "A", Side.SELL, kind=IntentType.FORCE_FLAT)) is True
    assert adapter._call_api.await_args.kwargs["qty"] == 1
    assert _dispatch(adapter, _cmd(2, "A", Side.SELL, kind=IntentType.FORCE_FLAT)) is False
    assert _dispatch(adapter, _cmd(3, "B", Side.SELL, kind=IntentType.FORCE_FLAT)) is True
    assert adapter._call_api.await_args.kwargs["qty"] == 2


@pytest.mark.parametrize(("strategy", "reason"), [("__flattener__", ""), ("A", "loss_exit:kill_switch")])
def test_a_platform_exit_closes_the_accounts_net(adapter, strategy: str, reason: str) -> None:
    _hold(adapter, A=1, B=2)
    _halt(adapter)
    cmd = _cmd(PLATFORM_EXIT_INTENT_ID_BASE, strategy, Side.SELL, kind=IntentType.FORCE_FLAT)
    cmd = dataclasses.replace(cmd, intent=dataclasses.replace(cmd.intent, reason=reason))
    assert _dispatch(adapter, cmd) is True
    assert adapter._call_api.await_args.kwargs["qty"] == 3
