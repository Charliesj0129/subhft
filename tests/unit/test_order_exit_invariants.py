"""What may leave for the broker while HALT, STORM or reduce-only holds, over every route an order can take.

Each case is judged by an oracle written from the rules, not from the code: HALT lets out a cancel, a
FORCE_FLAT, and a NEW that fits what its strategy and the account can still close. An AMEND is judged by the
order it reprices, never by the side it declares. A route added later belongs in ``ROUTES``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import threading
import time
import types
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hft_platform.contracts.constants import (
    FLATTENER_STRATEGY_ID,
    KERNEL_IDEMPOTENCY_KEY_PREFIX,
    PLATFORM_EXIT_INTENT_ID_BASE,
    PLATFORM_EXIT_INTENT_ID_END,
    is_platform_exit_identity,
)
from hft_platform.contracts.strategy import TIF, IntentType, OrderCommand, OrderIntent, Side, StormGuardState
from hft_platform.core.background_tasks import retained_count
from hft_platform.hotpath import assembly
from hft_platform.ops.position_flattener import PositionFlattener
from hft_platform.order.adapter import OrderAdapter, _UnprovenOrder
from hft_platform.risk.loss_exit import LossExitController, is_platform_exit
from hft_platform.risk.storm_guard import StormGuard
from hft_platform.services.system import HFTSystem

SYMBOL = "TMFL6"
SCALE = 10_000
FAR = 2**62
BOOKS = [{"A": 2, "B": -1}, {"A": -2, "B": 1}, {"A": 1, "B": 1}, {"A": 0, "B": 3}, {"A": 3, "B": 0}]
ROUTES = ["worker", "direct", "api_drain", "api_drain_typed", "order_drain"]


@pytest.fixture
def config(tmp_path, monkeypatch) -> Iterator[str]:
    path = tmp_path / "order.yaml"
    path.write_text("circuit_breaker:\n  threshold: 500\n", encoding="utf-8")
    monkeypatch.setenv("HFT_ORDER_MODE", "sim")
    monkeypatch.setenv("HFT_ORDER_ID_MAP_PERSIST_PATH", str(tmp_path / "ids.jsonl"))
    with patch("hft_platform.order.adapter.get_dlq", return_value=AsyncMock()):
        yield str(path)


def _adapter(config: str, state: StormGuardState, book: dict[str, int]) -> OrderAdapter:
    client = MagicMock(mode="simulation", activate_ca=False)
    client.get_exchange.return_value = "TAIFEX"
    built = OrderAdapter(config, asyncio.Queue(), client)
    built._broker_codec = MagicMock()
    built._metadata = SimpleNamespace(price_scale=lambda _s: SCALE)
    built.price_codec = SimpleNamespace(descale=lambda _s, price: price / SCALE)
    built._call_api = AsyncMock(side_effect=lambda *_a, **_k: {"seq_no": f"S{built._call_api.await_count}"})
    built._rejection_sink = asyncio.Queue()
    built.position_store = SimpleNamespace(
        positions={s: SimpleNamespace(symbol=SYMBOL, strategy_id=s, net_qty=q) for s, q in book.items()}
    )
    guard = StormGuard(
        position_provider=lambda _symbol, strategy: getattr(built.position_store.positions.get(strategy), "net_qty", 0)
    )
    guard.state = state
    built._storm_guard = guard
    built.running = False
    return built


def _cmd(kind: IntentType, side: Side, qty: int, key: str = "k1", number: int = 1, target: str = "") -> OrderCommand:
    intent = OrderIntent(
        number, "A", SYMBOL, kind, side, 100 * SCALE, qty, TIF.LIMIT, target or None, idempotency_key=key
    )
    return OrderCommand(number, intent, FAR, StormGuardState.NORMAL)


def _typed_frame(cmd: OrderCommand) -> tuple:
    intent = cmd.intent
    head = (intent.intent_id, intent.strategy_id, intent.symbol, int(intent.intent_type), int(intent.side))
    body = (intent.price, intent.qty, int(intent.tif), intent.target_order_id or "", 0, 0, "", "")
    frame = ("typed_intent_v1", *head, *body, intent.idempotency_key, 0, 0, "LMT")
    return ("typed_order_cmd_v1", cmd.cmd_id, cmd.deadline_ns, int(cmd.storm_guard_state), 0, frame)


async def _settle(adapter: OrderAdapter) -> None:
    while adapter._background_tasks:
        await asyncio.gather(*tuple(adapter._background_tasks))


async def _send(adapter: OrderAdapter, cmd: OrderCommand, route: str) -> None:
    if route == "worker":
        adapter.running = True
        await adapter.execute(cmd)
        worker = asyncio.create_task(adapter._api_worker())
        async with asyncio.timeout(30):
            while not adapter._api_queue.empty() or adapter._api_pending or adapter._api_inflight:
                await asyncio.sleep(0)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    elif route == "direct":
        await adapter.execute(cmd)
    else:
        if route == "order_drain":
            adapter.order_queue.put_nowait(cmd)
        else:
            adapter._api_queue.put_nowait(_typed_frame(cmd) if route == "api_drain_typed" else cmd)
        await adapter.drain_and_cancel(keep_halt_closes=True)
        await _settle(adapter)


def _fits(book: dict[str, int], side: Side, qty: int) -> bool:
    sign = 1 if side == Side.SELL else -1
    return qty <= min(max(0, sign * book["A"]), max(0, sign * sum(book.values())))


@pytest.mark.parametrize("book", BOOKS, ids=str)
@pytest.mark.parametrize("route", ROUTES)
def test_halt_lets_out_every_close_that_fits_and_nothing_else(config, route: str, book: dict[str, int]) -> None:
    async def run(side: Side, qty: int, key: str) -> None:
        adapter = _adapter(config, StormGuardState.HALT, book)
        await _send(adapter, _cmd(IntentType.NEW, side, qty, key), route)
        case = f"{route} {book} {side.name} {qty} {key}"
        expected = _fits(book, side, qty) and not key.startswith(KERNEL_IDEMPOTENCY_KEY_PREFIX)
        assert adapter._call_api.await_count == int(expected), case
        told = [adapter._rejection_sink.get_nowait() for _ in range(adapter._rejection_sink.qsize())]
        assert [(f.intent_id, f.was_approved) for f in told] == ([] if expected else [(1, False)]), case

    for side in (Side.BUY, Side.SELL):
        for qty in (1, 2, 3):
            asyncio.run(run(side, qty, "k1"))
    asyncio.run(run(Side.SELL if sum(book.values()) > 0 else Side.BUY, 1, "k1"))


@pytest.mark.parametrize("route", [route for route in ROUTES if route != "direct"])
def test_a_kernel_order_queued_before_halt_does_not_leave_during_it(config, route: str) -> None:
    async def run() -> None:
        adapter = _adapter(config, StormGuardState.HALT, {"A": 1})
        await _send(adapter, _cmd(IntentType.NEW, Side.SELL, 1, "hp-7"), route)
        assert adapter._call_api.await_count == 0
        assert adapter._rejection_sink.qsize() == 1

    asyncio.run(run())


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("target", ["opening", "closing"])
def test_halt_reprices_nothing(config, route: str, target: str) -> None:
    async def run() -> None:
        adapter = _adapter(config, StormGuardState.HALT, {"A": 1})
        side = Side.SELL if target == "closing" else Side.BUY
        _rest(adapter, 7, side, 1)
        await _send(adapter, _cmd(IntentType.AMEND, Side.SELL, 1, target="7"), route)
        assert "update_order" not in [call.args[0] for call in adapter._call_api.await_args_list]

    asyncio.run(run())


def _rest(adapter: OrderAdapter, number: int, side: Side, qty: int, symbol: str = SYMBOL) -> str:
    """Put an order of strategy A to work at the broker."""
    key = f"A:{number}"
    resting = dataclasses.replace(_cmd(IntentType.NEW, side, qty, f"k{number}", number).intent, symbol=symbol)
    adapter.live_orders[key] = {"seq_no": f"R{number}"}
    adapter._track_live_order_intent(key, resting, side)
    return key


@pytest.mark.parametrize("held", ["storm", "reduce_only", "normal"])
@pytest.mark.parametrize("book", BOOKS, ids=str)
def test_an_amend_is_judged_by_the_order_it_reprices(config, held: str, book: dict[str, int]) -> None:
    async def run(real: Side, declared: Side, qty: int) -> None:
        state = StormGuardState.STORM if held == "storm" else StormGuardState.NORMAL
        adapter = _adapter(config, state, book)
        adapter.platform_degrade_controller = SimpleNamespace(
            reduce_only_active=held == "reduce_only",
            allow_intent=lambda **_kwargs: True,
            reference_net_qty_after_fills=lambda _symbol, _net: None,
        )
        _rest(adapter, 7, real, qty)
        await adapter.execute(_cmd(IntentType.AMEND, declared, 1, target="7"))
        expected = real == declared and (held == "normal" or _fits(book, real, qty))
        assert adapter._call_api.await_count == int(expected), f"{held} {book} {real.name} {declared.name} {qty}"

    for real in (Side.BUY, Side.SELL):
        for declared in (Side.BUY, Side.SELL):
            for qty in (1, 3):
                asyncio.run(run(real, declared, qty))


def test_a_storm_refuses_to_reprice_an_order_it_has_no_record_of(config) -> None:
    async def run() -> None:
        adapter = _adapter(config, StormGuardState.STORM, {"A": 1})
        adapter.live_orders["A:7"] = {"seq_no": "R7"}
        assert not await adapter.execute(_cmd(IntentType.AMEND, Side.SELL, 1, target="7"))
        adapter._call_api.assert_not_awaited()

    asyncio.run(run())


def test_a_silent_broker_holds_an_amend_whose_target_opens(config) -> None:
    async def run() -> None:
        adapter = _adapter(config, StormGuardState.NORMAL, {"A": -1})
        _rest(adapter, 7, Side.SELL, 1)
        adapter._backpressure_blocks = lambda intent: intent.side == Side.SELL
        assert not await adapter._dispatch_to_api(_cmd(IntentType.AMEND, Side.SELL, 1, target="7"))
        adapter._call_api.assert_not_awaited()

    asyncio.run(run())


def test_a_close_sent_during_halt_keeps_working_only_while_it_still_closes(config) -> None:
    """The supervisor drains once a second for as long as HALT lasts."""

    async def run() -> None:
        adapter = _adapter(config, StormGuardState.HALT, {"A": 1})
        _rest(adapter, 7, Side.BUY, 1)
        await adapter.execute(_cmd(IntentType.NEW, Side.SELL, 1))
        close = adapter.live_orders["A:1"]

        def cancelled() -> list[object]:
            return [call.args[0] for call in adapter.client.cancel_order.call_args_list]

        for _ in range(2):
            await adapter.drain_and_cancel(keep_halt_closes=True)
        assert close not in cancelled() and {"seq_no": "R7"} in cancelled()
        adapter.position_store.positions["A"].net_qty = 0
        await adapter.drain_and_cancel(keep_halt_closes=True)
        assert close in cancelled()

    asyncio.run(run())


def test_shutdown_during_halt_leaves_no_order_working_and_sends_none(config) -> None:
    async def run() -> None:
        adapter = _adapter(config, StormGuardState.HALT, {"A": 2})
        await adapter.execute(_cmd(IntentType.NEW, Side.SELL, 1))
        adapter._api_queue.put_nowait(_cmd(IntentType.NEW, Side.SELL, 1, "k2", 2))
        assert await adapter.drain_and_cancel() == 1
        await _settle(adapter)
        assert adapter._call_api.await_count == 1
        assert adapter._rejection_sink.get_nowait().intent_id == 2

    asyncio.run(run())


def test_a_drained_close_past_its_deadline_is_dropped(config) -> None:
    async def run() -> None:
        adapter = _adapter(config, StormGuardState.HALT, {"A": 1})
        adapter._api_queue.put_nowait(dataclasses.replace(_cmd(IntentType.NEW, Side.SELL, 1), deadline_ns=1))
        await adapter.drain_and_cancel(keep_halt_closes=True)
        await _settle(adapter)
        adapter._call_api.assert_not_awaited()
        assert adapter._rejection_sink.qsize() == 1

    asyncio.run(run())


@pytest.mark.parametrize("broker", ["sends", "refuses", "raises"])
def test_a_drained_close_settles_its_gateway_entry(config, broker: str) -> None:
    async def run() -> None:
        adapter = _adapter(config, StormGuardState.HALT, {"A": 1})
        adapter._gateway_dedup = MagicMock()
        adapter._admission_release = MagicMock()
        adapter._handle_dispatch_exception = AsyncMock()
        outcome = {"sends": {"return_value": True}, "refuses": {"return_value": False}}
        adapter._dispatch_to_api = AsyncMock(**outcome.get(broker, {"side_effect": RuntimeError("down")}))
        cmd = _cmd(IntentType.NEW, Side.SELL, 1)
        await adapter._dispatch_direct(cmd)
        assert adapter._gateway_dedup.commit.call_count == int(broker == "sends")
        assert adapter._admission_release.call_count == int(broker != "sends")
        assert adapter._handle_dispatch_exception.await_count == int(broker == "raises")

    asyncio.run(run())


@pytest.mark.parametrize(
    ("kind", "side", "kept"),
    [
        (IntentType.CANCEL, Side.BUY, True),
        (IntentType.FORCE_FLAT, Side.SELL, True),
        (IntentType.NEW, Side.SELL, True),
        (IntentType.NEW, Side.BUY, False),
        (IntentType.AMEND, Side.SELL, False),
    ],
)
@pytest.mark.parametrize("shape", ["intent", "typed", "envelope", "typed_envelope", "command"])
def test_the_supervisor_drains_keep_the_same_orders_in_every_shape(config, kind, side, kept, shape) -> None:
    system = SimpleNamespace(order_adapter=_adapter(config, StormGuardState.HALT, {"A": 1}))
    cmd = _cmd(kind, side, 1)
    typed = _typed_frame(cmd)[5]
    item = {
        "intent": cmd.intent,
        "typed": typed,
        "envelope": SimpleNamespace(intent=cmd.intent),
        "typed_envelope": SimpleNamespace(payload=typed),
        "command": cmd,
    }[shape]
    assert HFTSystem._leaves_during_halt(system, item) is kept


@pytest.mark.parametrize("item", [None, (), ("typed_intent_v1", 1, "A", SYMBOL, 0, 9, 0, 1), ("typed_intent_v1",)])
def test_the_supervisor_drains_drop_what_they_cannot_read(config, item) -> None:
    system = SimpleNamespace(order_adapter=_adapter(config, StormGuardState.HALT, {"A": 1}))
    assert HFTSystem._leaves_during_halt(system, item) is False


def test_intent_id_ranges_of_strategies_platform_exits_and_kernel_do_not_meet() -> None:
    kernel = assembly.kernel_id_base(1_790_000_000 * 10**9) + 1
    strategy = 50_000
    platform = PLATFORM_EXIT_INTENT_ID_BASE
    assert strategy < platform < PLATFORM_EXIT_INTENT_ID_END <= kernel < 2**53
    assert [is_platform_exit(f"R47:{number}") for number in (strategy, platform, kernel)] == [False, True, False]
    assert not is_platform_exit_identity("R47", kernel, "loss_exit:x")
    assert is_platform_exit(f"R47:{PLATFORM_EXIT_INTENT_ID_END - 1}")
    assert not is_platform_exit(f"R47:{chr(0xB2)}")


def test_the_platforms_exits_cancel_a_resting_kernel_order() -> None:
    key = f"R47:{assembly.kernel_id_base(1_790_000_000 * 10**9) + 1}"
    [cancel] = LossExitController().cancel_intents([(key, "R47", SYMBOL)], now_ns=10**12)
    assert (cancel.intent_type, cancel.target_order_id) == (IntentType.CANCEL, key)


def test_a_rebuilt_kernel_starts_above_every_id_the_last_one_used(monkeypatch) -> None:
    built: list[dict[str, int]] = []
    monkeypatch.setattr("hft_platform.hotpath.engine.HotPathEngine", lambda *_a, **ids: built.append(ids))
    start_ns = 1_790_000_000 * 10**9
    for now_ns in (start_ns, start_ns + 10**9):
        monkeypatch.setattr(assembly.timebase, "now_ns", lambda now_ns=now_ns: now_ns)
        assembly._default_engine([SYMBOL], [SCALE], {})
    first, second = built
    assert set(first) == {"intent_id_base", "cmd_id_base"}
    assert all(second[name] - first[name] == 1 << 20 for name in first)


def _confirm_cancels(adapter: OrderAdapter) -> list[object]:
    """Let the broker confirm every cancel the way its callback does; returns the trades it was asked to cancel."""
    asked: list[object] = []
    loop = asyncio.get_running_loop()

    def cancel(trade: object) -> None:
        asked.append(trade)
        key = next(key for key, live in adapter.live_orders.items() if live is trade)
        strategy, _, number = key.partition(":")
        loop.call_soon_threadsafe(lambda: loop.create_task(adapter.on_terminal_state(strategy, number)))

    adapter.client.cancel_order.side_effect = cancel
    return asked


def test_the_flattener_closes_past_a_close_that_rests_during_halt(config) -> None:
    async def run() -> None:
        adapter = _adapter(config, StormGuardState.HALT, {"A": 1})
        asked = _confirm_cancels(adapter)
        await adapter.execute(_cmd(IntentType.NEW, Side.SELL, 1))
        result = await PositionFlattener(adapter.position_store, adapter).flatten_all()
        assert (len(asked), adapter._call_api.await_count, result.submitted, result.failed) == (1, 2, 1, 0)

    asyncio.run(run())


def test_the_flattener_reports_a_close_it_could_not_send(config) -> None:
    async def run() -> None:
        adapter = _adapter(config, StormGuardState.HALT, {"A": 1})
        await adapter.execute(_cmd(IntentType.NEW, Side.SELL, 1))
        assert await adapter.cancel_all_for_symbols([SYMBOL], timeout_s=0.05) == 1
        assert await adapter.cancel_all_for_symbols(["OTHER"], timeout_s=0.05) == 0
        with patch.object(OrderAdapter, "cancel_all_for_symbols", AsyncMock(return_value=1)):
            result = await PositionFlattener(adapter.position_store, adapter).flatten_all()
        assert (adapter._call_api.await_count, result.submitted, result.failed_symbols) == (
            1,
            0,
            ["RESTING_ORDERS", SYMBOL],
        )

    asyncio.run(run())


def test_a_close_that_outlives_its_halt_is_cancelled_at_the_next_one(config) -> None:
    async def run() -> None:
        adapter = _adapter(config, StormGuardState.NORMAL, {"A": 1})
        guard = adapter._storm_guard
        guard.trigger_halt("first")
        await adapter.execute(_cmd(IntentType.NEW, Side.SELL, 1))
        guard.trigger_halt("another cause of the same HALT")
        await adapter.drain_and_cancel(keep_halt_closes=True)
        assert adapter.client.cancel_order.call_count == 0
        guard.state = StormGuardState.NORMAL
        guard.trigger_halt("second")
        await adapter.drain_and_cancel(keep_halt_closes=True)
        assert adapter.client.cancel_order.call_count == 1

    asyncio.run(run())


@pytest.mark.parametrize("before, cancels", [(StormGuardState.HALT, 0), (StormGuardState.NORMAL, 1)])
def test_only_entering_halt_recalls_a_send_in_flight(config, before: StormGuardState, cancels: int) -> None:
    async def run() -> None:
        adapter = _adapter(config, before, {"A": 1})

        async def place(*_a: object, **_k: object) -> dict[str, str]:
            adapter._storm_guard.trigger_halt("raised during the send")
            return {"seq_no": "S1"}

        adapter._call_api = AsyncMock(side_effect=place)
        await adapter.execute(_cmd(IntentType.NEW, Side.SELL, 1))
        await _settle(adapter)
        assert adapter.client.cancel_order.call_count == cancels

    asyncio.run(run())


@pytest.mark.parametrize("asked", [False, True], ids=["before the broker was asked", "while the broker was asked"])
@pytest.mark.parametrize("route", ROUTES)
def test_an_order_whose_send_raises_is_unconfirmed_only_if_the_broker_was_asked(
    config, route: str, asked: bool
) -> None:
    async def run() -> None:
        adapter = _adapter(config, StormGuardState.HALT, {"A": 1})
        adapter._admission = MagicMock()
        failing = adapter._call_api if asked else adapter._broker_codec.encode_price_type
        failing.side_effect = ValueError("unexpected")
        await _send(adapter, _cmd(IntentType.NEW, Side.SELL, 1), route)
        feedback = adapter._rejection_sink.get_nowait()
        assert (list(adapter.live_orders), adapter._rejection_sink.qsize()) == ([], 0)
        assert (feedback.was_approved, adapter.close_room(SYMBOL, "A", Side.SELL)) == (asked, 0 if asked else 1)
        assert adapter._admission.release.called

    asyncio.run(run())


def test_a_drained_repeat_of_a_live_order_leaves_the_live_orders_slot_alone(config) -> None:
    async def run() -> None:
        adapter = _adapter(config, StormGuardState.NORMAL, {"A": 1})
        await adapter.execute(_cmd(IntentType.NEW, Side.SELL, 1))
        adapter.order_queue.put_nowait(_cmd(IntentType.NEW, Side.SELL, 1))
        await adapter.drain_and_cancel()
        assert adapter._rejection_sink.qsize() == 0

    asyncio.run(run())


def test_an_amend_dropped_by_the_worker_releases_no_slot(config) -> None:
    async def run() -> None:
        adapter = _adapter(config, StormGuardState.HALT, {"A": 1})
        adapter.running = True
        adapter._api_queue.put_nowait(_cmd(IntentType.AMEND, Side.SELL, 1, target="9"))
        worker = asyncio.create_task(adapter._api_worker())
        async with asyncio.timeout(30):
            while not adapter._api_queue.empty() or adapter._api_pending or adapter._api_inflight:
                await asyncio.sleep(0)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        assert (adapter._rejection_sink.qsize(), adapter._call_api.await_count) == (0, 0)

    asyncio.run(run())


@pytest.mark.parametrize("kind, told", [(IntentType.NEW, 1), (IntentType.AMEND, 0)])
def test_the_supervisor_gives_back_what_a_dropped_command_held(config, kind: IntentType, told: int) -> None:
    adapter = _adapter(config, StormGuardState.HALT, {"A": 1})
    adapter._admission = MagicMock()
    queue: asyncio.Queue = asyncio.Queue()
    system = SimpleNamespace(strategy_runner=SimpleNamespace(_rejection_queue=queue), order_adapter=adapter)
    cmd = _cmd(kind, Side.BUY, 1, target="9")
    HFTSystem._release_halt_drained(system, cmd)
    adapter._admission.release.assert_called_with(cmd)
    assert queue.qsize() == told


def test_the_supervisor_drops_a_close_past_its_deadline(config) -> None:
    system = SimpleNamespace(order_adapter=_adapter(config, StormGuardState.HALT, {"A": 1}))
    close = _cmd(IntentType.NEW, Side.SELL, 1)
    assert HFTSystem._leaves_during_halt(system, close)
    assert not HFTSystem._leaves_during_halt(system, dataclasses.replace(close, deadline_ns=1))


def test_kernel_builds_in_the_same_second_share_no_id() -> None:
    now_ns = 1_790_000_000 * 10**9
    first = assembly.kernel_id_base(now_ns)
    assert assembly.kernel_id_base(now_ns + 1) >= first + 2**20
    assert assembly.kernel_id_base(now_ns - 5 * 10**9) >= first + 2**21


def test_closes_a_reconnect_left_unproven_count_once_and_for_their_own_strategy(config) -> None:
    adapter = _adapter(config, StormGuardState.NORMAL, {"A": 5, "B": 5})
    unproven = {
        f"{owner}:{number}": _UnprovenOrder(
            dataclasses.replace(_cmd(IntentType.NEW, Side.SELL, qty, number=number).intent, strategy_id=owner),
            Side.SELL,
            None,
            0.0,
        )
        for owner, number, qty in [("A", 1, 1), ("B", 2, 2)]
    }
    adapter._drop_ended_unproven = lambda: unproven
    assert [adapter._pending_close_qty(SYMBOL, Side.SELL, owner) for owner in ("A", "B", None)] == [1, 2, 3]
    adapter.live_orders["A:1"] = object()
    adapter._track_live_order_intent("A:1", unproven["A:1"].intent, Side.SELL)
    assert adapter._pending_close_qty(SYMBOL, Side.SELL, "A") == 1


def test_a_cancel_that_fails_is_asked_again_until_the_order_ends(config) -> None:
    async def run() -> None:
        adapter = _adapter(config, StormGuardState.NORMAL, {"A": 0})
        _confirm_cancels(adapter)
        works = adapter.client.cancel_order.side_effect
        failures = [ConnectionError("blip")]

        def fails_once(trade: object) -> None:
            if failures:
                raise failures.pop()
            works(trade)

        adapter.client.cancel_order.side_effect = fails_once
        _rest(adapter, 5, Side.BUY, 3)
        assert await adapter.cancel_all_for_symbols([SYMBOL], timeout_s=20) == 0
        assert adapter.client.cancel_order.call_count == 2

    asyncio.run(run())


@pytest.mark.parametrize("hung", [1, 20])
def test_cancels_that_hang_stop_neither_other_cancels_nor_the_close(config, hung: int) -> None:
    """The broker calls of a flatten share one lane of 16, and a hung call keeps its place."""

    async def run() -> None:
        adapter = _adapter(config, StormGuardState.NORMAL, {"A": 1})
        adapter._call_api = types.MethodType(OrderAdapter._call_api, adapter)
        answer, asked, placed = threading.Event(), [], []

        def cancel(trade: dict[str, str]) -> None:
            asked.append(trade["seq_no"])
            if trade["seq_no"] != "R99":
                answer.wait(30)

        adapter.client.cancel_order = cancel
        adapter.client.place_order = lambda **kwargs: placed.append(kwargs["qty"]) or {"seq_no": "S"}
        for number in range(1, hung + 1):
            _rest(adapter, number, Side.BUY, 1)
        if hung == 1:
            asyncio.get_running_loop().call_later(0.05, _rest, adapter, 99, Side.BUY, 1)
        try:
            assert await adapter.cancel_all_for_symbols([SYMBOL], timeout_s=0.5) == hung + (hung == 1)
            assert await adapter.submit_intent(_cmd(IntentType.FORCE_FLAT, Side.SELL, 1, number=500).intent) is True
        finally:
            answer.set()
        assert (placed, len(asked)) == ([1], 2 if hung == 1 else 8)

    asyncio.run(run())


def test_a_cancel_a_strategy_already_sent_is_not_sent_twice_at_once(config) -> None:
    async def run() -> None:
        adapter = _adapter(config, StormGuardState.NORMAL, {"A": 0})
        _rest(adapter, 5, Side.BUY, 1)
        adapter._mark_cancel_inflight("A:5")
        assert await adapter.cancel_all_for_symbols([SYMBOL], timeout_s=0.1) == 1
        assert adapter.client.cancel_order.call_count == 0

    asyncio.run(run())


def test_a_flatten_drops_every_order_that_still_waits_to_be_sent(config) -> None:
    async def run() -> None:
        adapter = _adapter(config, StormGuardState.NORMAL, {"A": 1})
        adapter.order_queue.put_nowait(_cmd(IntentType.NEW, Side.BUY, 1, "k1", 1))
        adapter._api_queue.put_nowait(_typed_frame(_cmd(IntentType.NEW, Side.BUY, 1, "k2", 2)))
        adapter._api_queue.put_nowait(_cmd(IntentType.CANCEL, Side.BUY, 0, "k3", 3, target="9"))
        adapter._store_pending(_cmd(IntentType.NEW, Side.BUY, 1, "k4", 4))
        held = _cmd(IntentType.NEW, Side.BUY, 1, "k5", 5)
        adapter._api_inflight.append(held)
        assert await adapter.cancel_all_for_symbols([SYMBOL]) == 0
        assert await adapter._dispatch_to_api(held) is False
        told = [adapter._rejection_sink.get_nowait().intent_id for _ in range(adapter._rejection_sink.qsize())]
        assert (sorted(told), adapter._call_api.await_count) == ([1, 2, 4, 5], 0)
        assert (adapter.order_queue.qsize(), adapter._api_queue.qsize(), adapter._api_pending) == (0, 1, {})
        assert await adapter._dispatch_to_api(held) is True, "only the send that was waiting is refused"

    asyncio.run(run())


def test_a_flatten_leaves_other_symbols_and_the_platforms_exits_alone(config) -> None:
    async def run() -> None:
        adapter = _adapter(config, StormGuardState.NORMAL, {"A": 1})
        _rest(adapter, 5, Side.BUY, 1, symbol="OTHER")
        flat = dataclasses.replace(_cmd(IntentType.FORCE_FLAT, Side.SELL, 1).intent, strategy_id=FLATTENER_STRATEGY_ID)
        adapter.live_orders["exit"] = object()
        adapter._track_live_order_intent("exit", flat, Side.SELL)
        assert await adapter.cancel_all_for_symbols([SYMBOL], timeout_s=0.1) == 0
        assert await adapter.cancel_all_for_symbols(None, timeout_s=0.1) == 1

    asyncio.run(run())


def test_a_flatten_on_a_running_adapter_reports_the_refusal(config) -> None:
    async def run() -> None:
        adapter = _adapter(config, StormGuardState.NORMAL, {"A": 1})
        adapter.running = True
        adapter._storm_guard.set_position_conflict("test", True)
        result = await PositionFlattener(adapter.position_store, adapter).flatten_all()
        assert (result.submitted, result.failed_symbols, adapter._api_queue.qsize()) == (0, [SYMBOL], 0)

    asyncio.run(run())


def test_a_drained_repeat_of_an_order_that_timed_out_leaves_its_slot_alone(config) -> None:
    async def run() -> None:
        adapter = _adapter(config, StormGuardState.NORMAL, {"A": 1})
        first = _cmd(IntentType.NEW, Side.SELL, 1)
        await adapter._handle_dispatch_exception(intent=first.intent, cmd_id=1)
        assert adapter._rejection_sink.get_nowait().was_approved is True
        adapter.order_queue.put_nowait(_cmd(IntentType.NEW, Side.SELL, 1))
        await adapter.drain_and_cancel()
        assert adapter._rejection_sink.qsize() == 0

    asyncio.run(run())


def test_an_order_refused_for_an_inactive_certificate_frees_its_slot(config) -> None:
    async def run() -> None:
        adapter = _adapter(config, StormGuardState.NORMAL, {"A": 1})
        adapter.client.mode, adapter.client.activate_ca, adapter.client.ca_active = "other", True, False
        with patch.object(OrderAdapter, "_order_mode_refusal", return_value=""):
            assert await adapter._dispatch_to_api(_cmd(IntentType.NEW, Side.SELL, 1)) is False
        assert (adapter._call_api.await_count, list(adapter.live_orders)) == (0, [])
        assert adapter._rejection_sink.get_nowait().reason_code == "ca_not_active"

    asyncio.run(run())


def test_the_record_of_orders_not_given_to_the_broker_is_bounded(config) -> None:
    adapter = _adapter(config, StormGuardState.NORMAL, {"A": 1})
    for number in range(1030):
        adapter._note_unsent(f"A:{number}")
    assert len(adapter._unsent_orders) == 1024 and "A:1029" in adapter._unsent_orders


def test_a_caller_out_of_time_does_not_cut_a_send_off_halfway(config) -> None:
    async def run() -> None:
        adapter = _adapter(config, StormGuardState.NORMAL, {"A": 1})
        asked, answer = asyncio.Event(), asyncio.Event()

        async def slow_broker(*_args: object, **_kwargs: object) -> object:
            asked.set()
            await answer.wait()
            return SimpleNamespace(number=1)

        adapter._call_api = AsyncMock(side_effect=slow_broker)
        caller = asyncio.create_task(adapter.submit_intent(_cmd(IntentType.FORCE_FLAT, Side.SELL, 1).intent))
        await asked.wait()
        caller.cancel()
        await asyncio.gather(caller, return_exceptions=True)
        answer.set()
        async with asyncio.timeout(5):
            while retained_count():
                await asyncio.sleep(0)
        assert [getattr(trade, "number", None) for trade in adapter.live_orders.values()] == [1]

    asyncio.run(run())


def test_a_repeated_flatten_does_not_close_the_same_lots_twice(config) -> None:
    async def run() -> None:
        adapter = _adapter(config, StormGuardState.NORMAL, {"A": 2})
        flattener = PositionFlattener(adapter.position_store, adapter)
        assert (await flattener.flatten_all()).submitted == 1
        assert (await flattener.flatten_all()).failed_symbols == [SYMBOL]
        assert adapter._call_api.await_count == 1

    asyncio.run(run())


def test_a_flatten_waits_for_the_fills_of_an_order_it_ended(config) -> None:
    async def run() -> None:
        adapter = _adapter(config, StormGuardState.NORMAL, {"A": 0})
        adapter._fills_due["A:5"] = (SYMBOL, Side.BUY, 1, time.monotonic())
        assert adapter._fills_outstanding({"OTHER"}) is False
        asyncio.get_running_loop().call_later(0.1, adapter._record_fill_ledger, "A:5", 1)
        assert await adapter.cancel_all_for_symbols(None, timeout_s=20) == 0
        assert adapter.filled_qty_for("A:5") == 1

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["accepted", "not sent"])
def test_a_force_flat_that_timed_out_is_not_sent_again_while_it_may_exist(config, outcome: str) -> None:
    """Its lots are held until the broker's late answer: the order then works as any other, or never existed."""

    async def run() -> None:
        adapter = _adapter(config, StormGuardState.NORMAL, {"A": 2})
        adapter._call_api = types.MethodType(OrderAdapter._call_api, adapter)
        adapter._api_timeout_s = 0.5
        answer, sent = threading.Event(), []

        def place(**kwargs: object) -> dict[str, str]:
            sent.append(kwargs["qty"])
            answer.wait(30)
            if outcome == "not sent":
                raise ValueError("session is not up")
            return {"seq_no": "S"}

        adapter.client.place_order = place
        flattener = PositionFlattener(adapter.position_store, adapter)
        try:
            for _ in range(3):
                assert (await flattener.flatten_all()).failed == 1
            assert sent == [2]
        finally:
            answer.set()
        async with asyncio.timeout(10):
            while adapter._get_phantom_records().get(f"{FLATTENER_STRATEGY_ID}:{flattener._intent_counter - 2}"):
                await asyncio.sleep(0.01)
            while outcome == "accepted" and not adapter.live_orders:
                await asyncio.sleep(0.01)
        assert list(adapter.live_orders.values()) == ([{"seq_no": "S"}] if outcome == "accepted" else [])
        assert adapter.close_room(SYMBOL, "A", Side.SELL) == (0 if outcome == "accepted" else 2)
        assert (adapter.client.cancel_order.call_count, adapter._rejection_sink.qsize()) == (0, 0)

    asyncio.run(run())


def test_a_force_flat_nobody_answered_for_gives_no_slot_back_at_its_ttl(config) -> None:
    async def run() -> None:
        adapter = _adapter(config, StormGuardState.NORMAL, {"A": 1})
        flat = _cmd(IntentType.FORCE_FLAT, Side.SELL, 1).intent
        with adapter._phantom_lock:
            adapter._register_phantom(flat)
        assert adapter.close_room(SYMBOL, "A", Side.SELL) == 0
        assert await adapter._release_phantoms(adapter._due_phantoms(0), 0) == 1
        assert (adapter.close_room(SYMBOL, "A", Side.SELL), adapter._rejection_sink.qsize()) == (1, 0)

    asyncio.run(run())


def test_a_broker_error_before_the_send_frees_the_slot(config) -> None:
    async def run() -> None:
        adapter = _adapter(config, StormGuardState.NORMAL, {"A": 1})
        adapter._broker_codec.encode_price_type.side_effect = RuntimeError("codec not ready")
        await _send(adapter, _cmd(IntentType.NEW, Side.SELL, 1), "direct")
        assert (adapter._rejection_sink.qsize(), list(adapter.live_orders), adapter._unsent_orders) == (1, [], {})

    asyncio.run(run())
