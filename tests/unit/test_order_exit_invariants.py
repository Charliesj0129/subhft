"""What may leave for the broker while HALT, STORM or reduce-only holds, over every route an order can take.

Each case is judged by an oracle written from the rules, not from the code: HALT lets out a cancel, a
FORCE_FLAT, and a NEW that fits what its strategy and the account can still close. An AMEND is judged by the
order it reprices, never by the side it declares. A route added later belongs in ``ROUTES``.
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hft_platform.contracts.constants import (
    KERNEL_IDEMPOTENCY_KEY_PREFIX,
    PLATFORM_EXIT_INTENT_ID_BASE,
    PLATFORM_EXIT_INTENT_ID_END,
    is_platform_exit_identity,
)
from hft_platform.contracts.strategy import TIF, IntentType, OrderCommand, OrderIntent, Side, StormGuardState
from hft_platform.hotpath import assembly
from hft_platform.order.adapter import OrderAdapter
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


def _rest(adapter: OrderAdapter, number: int, side: Side, qty: int) -> str:
    """Put an order of strategy A to work at the broker."""
    key = f"A:{number}"
    resting = _cmd(IntentType.NEW, side, qty, f"k{number}", number).intent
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
        await adapter._dispatch_drained(cmd)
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
