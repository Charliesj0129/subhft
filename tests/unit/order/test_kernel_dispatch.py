from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

from hft_platform.contracts.strategy import Side, StormGuardState
from hft_platform.core.rate_limiter import PerSymbolRateResult
from hft_platform.hotpath import layout as L
from hft_platform.hotpath.dispatch_control import DC_WIDTH, DG_ALL, publish_dispatch_control
from hft_platform.hotpath.window_recorder import WR_SDK, WindowRecorder
from hft_platform.order.adapter import OrderAdapter
from hft_platform.order.command_consumer import ABORT_NOT_SENT, V_ABORT_GATE, ConsumerConfigError, DispatchNotSent
from hft_platform.order.kernel_dispatch import DirectDispatcher, PreparedKernelSend, ShadowStampDispatcher
from tests.unit.test_command_consumer import NOW, Rig
from tests.unit.test_order_adapter_safety import _make_adapter, _make_cmd, _make_intent


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_ORDER_ID_MAP_PERSIST_PATH", str(tmp_path / "ids.jsonl"))
    monkeypatch.setenv("HFT_ORDER_MODE", "sim")
    client = SimpleNamespace(
        mode="simulation", activate_ca=False, place_order=MagicMock(), get_exchange=lambda symbol: "TSE"
    )
    result = _make_adapter(tmp_path, client)
    result._broker_codec = SimpleNamespace(
        encode_side=lambda side: "Buy", encode_tif=lambda tif: "ROD", encode_price_type=lambda value: value
    )
    result.metadata = SimpleNamespace(
        exchange=lambda symbol: "TSE", product_type=lambda symbol: "Stock", order_params=lambda symbol: {}
    )
    result.price_codec = SimpleNamespace(descale=lambda symbol, price: price / 10000)
    monkeypatch.setattr(OrderAdapter, "_next_custom_field_token", lambda self: "000001")
    monkeypatch.setattr(OrderAdapter, "_maybe_persist_order_id_map", lambda self, **kwargs: None)
    return result


def test_shadow_stamp_rejects_and_releases_pending_without_broker() -> None:
    recorder = WindowRecorder(8)
    dispatch = ShadowStampDispatcher()
    rig = Rig(dispatch=dispatch, recorder=recorder)
    rig.publish(qty=3)
    assert rig.consumer.step() == 0
    assert rig.reserved() == (0, 0)
    assert rig.consumer.aborted[ABORT_NOT_SENT] == 1
    assert rig.feedback == [(L.FBK_RISK_FEEDBACK, 0, 0, 3)]
    assert recorder.snapshot()[0, WR_SDK] > 0
    assert dispatch.__slots__ == ("commands",)


@pytest.mark.parametrize("case", ["zero", "stale", "unknown", "epoch", "torn"])
def test_dispatch_gate_refuses_before_builder_for_invalid_control(case) -> None:
    ctl = np.zeros(DC_WIDTH, dtype=np.int64)
    publish_dispatch_control(ctl, 1, 5, NOW + 100, DG_ALL)
    if case == "zero":
        ctl[:] = 0
    elif case == "stale":
        ctl[3] = NOW
    elif case == "unknown":
        ctl[1] = 2
    elif case == "epoch":
        ctl[2] = 6
    else:
        ctl[0] |= 1
    rig = Rig(dispatch_ctl=ctl)
    rig.publish()
    rig.ring.slots[0, L.CMD_DISPATCH_EPOCH] = 5
    assert rig.consumer.step() == V_ABORT_GATE
    assert rig.builder.calls == 0
    assert rig.dispatch.calls == 0
    assert rig.reserved() == (0, 0)


def test_busy_idle_refuses_unpinned_consumer() -> None:
    with pytest.raises(ConsumerConfigError, match="pinned"):
        Rig(idle_policy="busy")
    rig = Rig(idle_policy="busy", cpu=0)
    assert rig.consumer._idle_policy == "busy"


REFUSALS = (
    "disabled",
    "sim_real",
    "halt",
    "capacity",
    "symbol_rate",
    "strategy_cb",
    "global_cb",
    "rate",
    "degrade",
    "shadow",
    "invalid_client",
    "dedup",
    "dedup_capacity",
)


@pytest.mark.asyncio
async def test_prepare_asks_the_reduce_only_gate_again_when_it_registers_the_order(adapter, monkeypatch) -> None:
    """Another close can be registered between the shared gate and this registration."""
    answers = iter([True, False])
    monkeypatch.setattr(OrderAdapter, "_platform_degrade_allows", lambda self, intent: next(answers))

    assert await adapter.prepare_kernel_send(_make_cmd(_make_intent()), 1) is None
    assert adapter.live_orders == {}
    assert adapter._live_order_intents == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", REFUSALS)
async def test_prepare_gate_matches_execute_refusals_without_sdk(adapter, monkeypatch, case) -> None:
    cmd = _make_cmd(_make_intent(idempotency_key="unique"))
    if case == "disabled":
        adapter._order_mode = "disabled"
    elif case == "sim_real":
        adapter.client.mode = "real"
    elif case == "halt":
        adapter._storm_guard = SimpleNamespace(state=StormGuardState.HALT, is_halt_exempt=lambda strategy: False)
    elif case == "capacity":
        monkeypatch.setattr(OrderAdapter, "_live_order_capacity_reached", lambda self: True)
    elif case == "symbol_rate":
        adapter.per_symbol_rate_limiter = SimpleNamespace(check=lambda symbol: PerSymbolRateResult.HARD)
    elif case == "strategy_cb":
        adapter.strategy_cb_mgr = SimpleNamespace(is_open=lambda strategy: True)
    elif case == "global_cb":
        adapter.circuit_breaker = SimpleNamespace(is_open=lambda: True)
    elif case == "rate":
        monkeypatch.setattr(OrderAdapter, "check_rate_limit", lambda self: False)
    elif case == "degrade":
        monkeypatch.setattr(OrderAdapter, "_platform_degrade_allows", lambda self, intent: False)
    elif case == "shadow":
        adapter.shadow_sink.enabled = True
    elif case == "invalid_client":
        monkeypatch.setattr(OrderAdapter, "_validate_client", lambda self, intent: False)
    else:
        adapter._dedup_store = SimpleNamespace(
            commit=lambda *args: None,
            check_or_reserve_protected=lambda key: SimpleNamespace(
                key="" if case == "dedup_capacity" else key,
                approved=True,
                reason_code="DEDUP_CAPACITY" if case == "dedup_capacity" else "OK",
            ),
        )
    expected = await adapter.execute_with_outcome(cmd)
    prepared = await adapter.prepare_kernel_send(cmd, 1)
    assert expected is not True
    from hft_platform.hotpath import dispatch_control as dc

    gate = {
        "disabled": "order_mode",
        "sim_real": "session",
        "halt": "halt",
        "capacity": "capacity",
        "symbol_rate": "symbol_rate",
        "strategy_cb": "strategy_cb",
        "global_cb": "global_cb",
        "rate": "rate",
        "degrade": "degrade",
        "shadow": "shadow",
        "invalid_client": "client",
        "dedup": "dedup",
        "dedup_capacity": "dedup",
    }[case]
    ctl = np.zeros(dc.DC_WIDTH, dtype=np.int64)
    dc.publish_dispatch_control(ctl, 1, 1, NOW + 100, dc.DG_ALL)
    ctl[dc.DISPATCH_GATE_WORDS[gate]] = 0
    assert dc.dispatch_control_allows(ctl, 1, NOW) == (expected is True)
    assert prepared is None
    adapter.client.place_order.assert_not_called()
    assert not adapter.live_orders


@pytest.mark.asyncio
async def test_prepare_registers_fill_token_before_sdk_and_tracks_trade(adapter) -> None:
    cmd = _make_cmd(_make_intent(idempotency_key="fill-key"))
    ticket = await adapter.prepare_kernel_send(cmd, 1)
    assert ticket is not None
    key = f"{cmd.intent.strategy_id}:{cmd.intent.intent_id}"
    assert adapter.order_id_map["000001"] == key
    assert adapter.peek_order_key_from_pending_candidates([cmd.intent.symbol], "Buy") == key
    adapter.client.place_order.assert_not_called()
    trade = SimpleNamespace(order=SimpleNamespace(id="broker1"), status=SimpleNamespace(id="status1"))
    adapter.complete_kernel_send(cmd, trade)
    await asyncio.gather(*tuple(adapter._background_tasks))
    assert adapter.live_orders[key] is trade
    assert adapter.order_id_map["broker1"] == key
    assert key not in adapter._pending_order_keys


def make_direct(adapter, loop, *, mark_sent=lambda cmd: True, validate=lambda cmd: True):
    ctl = np.zeros(DC_WIDTH, dtype=np.int64)
    publish_dispatch_control(ctl, 1, 1, time.monotonic_ns() + 10_000_000_000, DG_ALL)
    from hft_platform.hotpath.dispatch_control import DG_CANCEL, DG_NEW, dispatch_control_allows

    assert dispatch_control_allows(ctl, 1, time.monotonic_ns(), DG_NEW)
    assert dispatch_control_allows(ctl, 1, time.monotonic_ns(), DG_CANCEL)
    return DirectDispatcher(adapter.client, adapter, loop, ctl, time.monotonic_ns, mark_sent, validate)


@pytest.mark.asyncio
async def test_direct_disabled_after_preparation_never_calls_sdk_and_releases(adapter) -> None:
    cmd = _make_cmd(_make_intent(idempotency_key="disabled-key"))
    ticket = await adapter.prepare_kernel_send(cmd, 1)
    adapter._order_mode = "disabled"
    direct = make_direct(adapter, asyncio.get_running_loop())
    with pytest.raises(DispatchNotSent, match="registration refused"):
        direct.dispatch_row(ticket, np.zeros(L.CMD_WIDTH, dtype=np.int64))
    await asyncio.sleep(0)
    adapter.client.place_order.assert_not_called()
    assert not adapter.live_orders


@pytest.mark.asyncio
async def test_direct_pre_entry_error_releases_but_after_entry_error_retains(adapter) -> None:
    cmd = _make_cmd(_make_intent(idempotency_key="exception-key"))
    ticket = await adapter.prepare_kernel_send(cmd, 1)

    def broken_owner(cmd):
        raise RuntimeError("before SDK")

    direct = make_direct(adapter, asyncio.get_running_loop(), mark_sent=broken_owner)
    row = np.zeros(L.CMD_WIDTH, dtype=np.int64)
    with pytest.raises(DispatchNotSent, match="before SDK"):
        direct.dispatch_row(ticket, row)
    await asyncio.sleep(0)
    assert not adapter.live_orders
    assert row[L.CMD_SDK_TSC] == 0
    adapter.client.place_order.assert_not_called()
    cmd2 = _make_cmd(_make_intent(intent_id=2, idempotency_key="after-key"), cmd_id=2)
    ticket2 = await adapter.prepare_kernel_send(cmd2, 1)
    adapter.client.place_order.side_effect = RuntimeError("after entry")
    direct2 = make_direct(adapter, asyncio.get_running_loop())
    with pytest.raises(RuntimeError, match="after entry"):
        direct2.dispatch_row(ticket2, row)
    await asyncio.sleep(0)
    await asyncio.gather(*tuple(adapter._background_tasks))
    assert row[L.CMD_SDK_TSC] > 0
    assert adapter.peek_order_key_from_pending_candidates([cmd2.intent.symbol], "Buy") == f"{cmd2.intent.strategy_id}:2"
    assert adapter._get_phantom_records()


@pytest.mark.asyncio
async def test_direct_marks_sent_before_sdk_and_refuses_ticket_reuse(adapter) -> None:
    cmd = _make_cmd(_make_intent(idempotency_key="once-key"))
    ticket = await adapter.prepare_kernel_send(cmd, 1)
    actions = []
    adapter.client.place_order.side_effect = lambda **kwargs: actions.append("sdk")
    direct = make_direct(adapter, asyncio.get_running_loop(), mark_sent=lambda cmd: actions.append("sent") or True)
    direct.dispatch_row(ticket, np.zeros(L.CMD_WIDTH, dtype=np.int64))
    with pytest.raises(DispatchNotSent, match="consumed"):
        direct.dispatch_row(ticket, np.zeros(L.CMD_WIDTH, dtype=np.int64))
    assert actions == ["sent", "sdk"]
    await asyncio.sleep(0)
    await asyncio.gather(*tuple(adapter._background_tasks))


@pytest.mark.asyncio
async def test_direct_refuses_without_authoritative_gate_owner(adapter) -> None:
    cmd = _make_cmd(_make_intent())
    ticket = PreparedKernelSend(cmd, {}, 1)
    direct = make_direct(adapter, asyncio.get_running_loop(), validate=None)
    with pytest.raises(DispatchNotSent, match="owner unavailable"):
        direct.dispatch_row(ticket, np.zeros(L.CMD_WIDTH, dtype=np.int64))
    await asyncio.sleep(0)
    adapter.client.place_order.assert_not_called()


def test_dispatch_gate_allows_current_epoch_before_builder() -> None:
    ctl = np.zeros(DC_WIDTH, dtype=np.int64)
    publish_dispatch_control(ctl, 1, 5, NOW + 100, DG_ALL)
    rig = Rig(dispatch_ctl=ctl)
    rig.publish()
    rig.ring.slots[0, L.CMD_DISPATCH_EPOCH] = 5
    assert rig.consumer.step() == 0
    assert rig.builder.calls == 1
    assert rig.dispatch.calls == 1


def test_busy_idle_never_sleeps_when_empty(monkeypatch) -> None:
    from hft_platform.order import command_consumer as cc

    rig = Rig(idle_policy="busy", cpu=0)
    sleeper = MagicMock()
    monkeypatch.setattr(cc, "time", SimpleNamespace(sleep=sleeper))
    monkeypatch.setattr(cc, "os", SimpleNamespace(sched_setaffinity=lambda pid, cpus: None))

    def one_idle(spin):
        rig.consumer._stop.set()
        return cc.V_IDLE

    monkeypatch.setattr(rig.consumer, "step", one_idle)
    rig.consumer._run()
    sleeper.assert_not_called()
    assert rig.consumer.idle_sleeps == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["broker_stall", "token", "ca", "codec", "expired", "epoch"])
async def test_prepare_boundary_refusals_never_enter_sdk(adapter, monkeypatch, case) -> None:
    cmd = _make_cmd(_make_intent(idempotency_key="boundary-key"))
    epoch = 1
    if case == "broker_stall":
        monkeypatch.setattr(OrderAdapter, "_backpressure_blocks", lambda self, intent: True)
    elif case == "token":
        monkeypatch.setattr(OrderAdapter, "_next_custom_field_token", lambda self: None)
    elif case == "ca":
        adapter.client.activate_ca = True
        adapter.client.ca_active = False
    elif case == "codec":
        adapter._broker_codec = None
    elif case == "expired":
        cmd.deadline_ns = 1
    else:
        epoch = 0
    assert await adapter.prepare_kernel_send(cmd, epoch) is None
    adapter.client.place_order.assert_not_called()
    assert not adapter.live_orders


@pytest.mark.asyncio
async def test_registration_does_not_resurrect_early_terminal(adapter) -> None:
    cmd = _make_cmd(_make_intent(idempotency_key="early-terminal"))
    assert await adapter.prepare_kernel_send(cmd, 1) is not None
    key = f"{cmd.intent.strategy_id}:{cmd.intent.intent_id}"
    adapter._mark_finished(key)
    trade = SimpleNamespace(order=SimpleNamespace(id="terminal1"), status=SimpleNamespace(id="terminal2"))
    adapter.complete_kernel_send(cmd, trade)
    await asyncio.gather(*tuple(adapter._background_tasks))
    assert key not in adapter.live_orders
    assert key not in adapter._pending_order_keys


@pytest.mark.asyncio
async def test_cancel_side_expands_only_matching_loop_live_orders(adapter, monkeypatch) -> None:
    from unittest.mock import AsyncMock

    from hft_platform.contracts.strategy import IntentType
    from hft_platform.order.kernel_dispatch import LoopCancelSide

    matching = _make_intent(intent_id=1)
    opposite = _make_intent(intent_id=2, side=Side.SELL)
    unrelated = _make_intent(intent_id=3, strategy_id="other")
    for intent in (matching, opposite, unrelated):
        key = f"{intent.strategy_id}:{intent.intent_id}"
        adapter.live_orders[key] = object()
        adapter._track_live_order_intent(key, intent, intent.side)
    execute = AsyncMock(return_value=True)
    monkeypatch.setattr(OrderAdapter, "execute_with_outcome", execute)
    handler = LoopCancelSide(asyncio.get_running_loop(), adapter, [matching.symbol], matching.strategy_id)
    fields = np.zeros(L.CMD_WIDTH, dtype=np.int64)
    fields[L.CMD_KIND] = L.OP_CANCEL_SIDE
    fields[L.CMD_SIDE] = L.SIDE_BUY
    handler(fields)
    await asyncio.sleep(0)
    await asyncio.gather(*tuple(adapter._background_tasks))
    assert execute.await_count == 1
    command = execute.await_args.args[0]
    assert command.intent.intent_type == IntentType.CANCEL
    assert command.intent.target_order_id == f"{matching.strategy_id}:1"
    assert command.intent.side == Side.BUY


@pytest.mark.asyncio
async def test_direct_ledger_reject_unsent_before_entry_and_reserves_after_entry(adapter) -> None:
    from hft_platform.risk.pending_exposure import PendingExposureLedger

    ledger = PendingExposureLedger()
    ledger.set_strategy_position("s", "X", 0)
    ledger.set_position("a", "s", "X", 0)
    scope = ("a", "s", "X", "BUY")
    first = ledger.admit(scope, 2, 10, 10)
    first_key = (*scope, first["order_id"])
    cmd = _make_cmd(_make_intent(idempotency_key="ledger-before"))
    adapter.set_admission(SimpleNamespace(release=lambda command: ledger.reject_unsent(first_key)))
    ticket = await adapter.prepare_kernel_send(cmd, 1)
    direct = make_direct(adapter, asyncio.get_running_loop(), validate=lambda command: False)
    with pytest.raises(DispatchNotSent):
        direct.dispatch_row(ticket, np.zeros(L.CMD_WIDTH, dtype=np.int64))
    await asyncio.sleep(0)
    assert ledger.sums("a", "s", "X", "BUY") == (0, 0)
    second = ledger.admit(scope, 3, 10, 10)
    second_key = (*scope, second["order_id"])
    adapter.set_admission(SimpleNamespace(release=lambda command: ledger.reject_unsent(second_key)))
    cmd2 = _make_cmd(_make_intent(intent_id=2, idempotency_key="ledger-after"), cmd_id=2)
    ticket2 = await adapter.prepare_kernel_send(cmd2, 1)
    adapter.client.place_order.side_effect = RuntimeError("unknown")
    direct2 = make_direct(
        adapter, asyncio.get_running_loop(), mark_sent=lambda command: ledger.mark_sent(second_key) is not None
    )
    with pytest.raises(RuntimeError, match="unknown"):
        direct2.dispatch_row(ticket2, np.zeros(L.CMD_WIDTH, dtype=np.int64))
    await asyncio.sleep(0)
    await asyncio.gather(*tuple(adapter._background_tasks))
    assert ledger.sums("a", "s", "X", "BUY") == (3, 0)


@pytest.mark.asyncio
async def test_unknown_registration_after_terminal_creates_no_phantom(adapter) -> None:
    cmd = _make_cmd(_make_intent(idempotency_key="unknown-terminal"))
    assert await adapter.prepare_kernel_send(cmd, 1) is not None
    key = f"{cmd.intent.strategy_id}:{cmd.intent.intent_id}"
    adapter._mark_finished(key)
    adapter.complete_kernel_send(cmd, None)
    await asyncio.gather(*tuple(adapter._background_tasks))
    assert not adapter._get_phantom_records()


@pytest.mark.asyncio
async def test_prepare_refuses_full_command_tracking_maps(adapter) -> None:
    cmd = _make_cmd(_make_intent(idempotency_key="maps-full"))
    adapter._cmd_map_max_size = 1
    adapter._cmd_created_ns_map["existing"] = 1
    assert await adapter.prepare_kernel_send(cmd, 1) is None
    assert adapter._cmd_created_ns_map == {"existing": 1}
    adapter.client.place_order.assert_not_called()


@pytest.mark.asyncio
async def test_registration_failure_disables_orders_and_surfaces_to_loop(adapter, monkeypatch) -> None:
    from unittest.mock import AsyncMock

    cmd = _make_cmd(_make_intent(idempotency_key="registration-error"))
    assert await adapter.prepare_kernel_send(cmd, 1) is not None
    monkeypatch.setattr(OrderAdapter, "_register_broker_ids", AsyncMock(side_effect=RuntimeError("registration")))
    loop = asyncio.get_running_loop()
    errors = []
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda loop, context: errors.append(context))
    try:
        adapter.complete_kernel_send(cmd, object())
        results = await asyncio.gather(*tuple(adapter._background_tasks), return_exceptions=True)
        await asyncio.sleep(0)
        assert isinstance(results[0], RuntimeError)
        assert adapter._order_mode == "disabled"
        assert errors[0]["message"] == "kernel send registration failed; orders disabled"
        assert f"{cmd.intent.strategy_id}:{cmd.intent.intent_id}" in adapter.live_orders
    finally:
        loop.set_exception_handler(previous)


@pytest.mark.parametrize(
    "gate",
    [
        "order_mode",
        "session",
        "halt",
        "dedup",
        "capacity",
        "symbol_rate",
        "strategy_cb",
        "global_cb",
        "rate",
        "degrade",
        "shadow",
        "client",
        "backpressure",
        "deadline",
        "codec",
        "ca",
        "token",
        "price_type",
        "exchange",
        "tracking",
        "correlation",
        "api_capacity",
        "broker_capacity",
        "admission",
        "journal",
    ],
)
@pytest.mark.parametrize("value", [0, 2, -1])
def test_mirrored_gate_refuses_each_missing_or_unknown_word(gate, value) -> None:
    from hft_platform.hotpath import dispatch_control as dc

    ctl = np.zeros(dc.DC_WIDTH, dtype=np.int64)
    dc.publish_dispatch_control(ctl, 1, 5, NOW + 100, dc.DG_ALL)
    ctl[dc.DISPATCH_GATE_WORDS[gate]] = value
    assert not dc.dispatch_control_allows(ctl, 5, NOW, dc.DG_NEW)


@pytest.mark.asyncio
async def test_direct_registers_before_sdk_with_consumer_thread_and_loop_completion(adapter, monkeypatch) -> None:
    import threading

    ticket = await adapter.prepare_kernel_send(_make_cmd(_make_intent(), deadline_ns=0), 1)
    actions = []
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    completed = asyncio.Event()
    loop_thread = threading.get_ident()
    original = adapter.register_kernel_send
    finish = adapter.complete_kernel_send

    def register(self, ticket):
        actions.append(("register", threading.get_ident()))
        return original(ticket)

    def complete(self, cmd, trade):
        actions.append(("complete", threading.get_ident()))
        finish(cmd, trade)
        completed.set()

    def place(**kwargs):
        actions.append((threading.current_thread().name, threading.get_ident()))
        key = f"{ticket.cmd.intent.strategy_id}:{ticket.cmd.intent.intent_id}"
        assert adapter.order_id_map["000001"] == key
        loop.call_soon_threadsafe(entered.set)
        return SimpleNamespace(order=SimpleNamespace(id="early"), status=SimpleNamespace(id="early"))

    adapter.client.place_order = place
    direct = make_direct(adapter, loop)
    monkeypatch.setattr(OrderAdapter, "register_kernel_send", register)
    monkeypatch.setattr(OrderAdapter, "complete_kernel_send", complete)
    rig = Rig(dispatch=direct, builder=lambda fields: ticket)
    rig.publish()
    rig.consumer.start()
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        await asyncio.wait_for(completed.wait(), timeout=5)
        await asyncio.wait_for(asyncio.gather(*tuple(adapter._background_tasks)), timeout=5)
    finally:
        rig.consumer.stop()
    assert actions[0] == ("register", loop_thread)
    assert actions[1][0] == "order-command-consumer"
    assert actions[1][1] != loop_thread
    assert actions[2] == ("complete", loop_thread)
    assert adapter.order_id_map["early"].endswith(":1")


@pytest.mark.asyncio
async def test_direct_cancel_calls_sdk_on_consumer_and_preserves_halt_exemption(adapter) -> None:
    import threading

    from hft_platform.contracts.strategy import IntentType

    original = _make_intent(intent_id=1)
    target_key = f"{original.strategy_id}:1"
    target = SimpleNamespace(order=SimpleNamespace(id="cancel-me"))
    adapter.live_orders[target_key] = target
    adapter._track_live_order_intent(target_key, original, original.side)
    adapter.client.cancel_order = MagicMock(return_value=True)
    adapter._storm_guard = SimpleNamespace(state=StormGuardState.HALT)
    cmd = _make_cmd(_make_intent(intent_id=2, intent_type=IntentType.CANCEL, target_order_id=target_key))
    ticket = await adapter.prepare_kernel_send(cmd, 1)
    assert ticket is not None
    called = []
    adapter.client.cancel_order.side_effect = lambda trade: called.append((trade, threading.get_ident())) or True
    loop_thread = threading.get_ident()
    direct = make_direct(adapter, asyncio.get_running_loop())
    done = asyncio.Event()
    errors = []
    loop = asyncio.get_running_loop()

    def consume():
        try:
            direct.dispatch_row(ticket, np.zeros(L.CMD_WIDTH, dtype=np.int64))
        except BaseException as exc:
            errors.append(exc)
        finally:
            loop.call_soon_threadsafe(done.set)

    thread = threading.Thread(target=consume, daemon=True)
    thread.start()
    await asyncio.wait_for(done.wait(), timeout=5)
    thread.join(timeout=1)
    assert not thread.is_alive()
    assert not errors
    await asyncio.sleep(0)
    await asyncio.wait_for(asyncio.gather(*tuple(adapter._background_tasks)), timeout=5)
    assert called[0][0] is target
    assert called[0][1] != loop_thread
    assert adapter._is_cancel_inflight(target_key)
    assert target_key in adapter.live_orders


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case,cancel,allowed,gate",
    [
        ("sim", False, True, "order_mode"),
        ("disabled", True, True, "order_mode"),
        ("halt", False, False, "halt"),
        ("halt", True, True, "halt"),
        ("kill_hold", False, False, "halt"),
        ("kill_hold", True, True, "halt"),
        ("unknown", False, False, "halt"),
        ("unknown", True, True, "halt"),
        ("reduce_open", False, False, "degrade"),
        ("reduce_close", False, True, "degrade"),
        ("reduce_open", True, True, "degrade"),
    ],
)
async def test_control_gate_verdict_matches_adapter_state_table(adapter, case, cancel, allowed, gate) -> None:
    from hft_platform.contracts.strategy import IntentType
    from hft_platform.hotpath import dispatch_control as dc
    from hft_platform.risk.storm_guard import StormGuard

    intent = _make_intent(intent_type=IntentType.CANCEL if cancel else IntentType.NEW)
    if case == "disabled":
        adapter._order_mode = "disabled"
    elif case in ("halt", "kill_hold", "unknown"):
        guard = StormGuard()
        guard.state = 99 if case == "unknown" else StormGuardState.HALT
        if case == "kill_hold":
            guard.set_kill_switch_hold(True)
        adapter._storm_guard = guard
    elif case in ("reduce_open", "reduce_close"):
        adapter.platform_degrade_controller = SimpleNamespace(
            reduce_only_active=True,
            reference_net_qty_after_fills=lambda symbol, local_net: -1 if case == "reduce_close" else 0,
        )
        held = SimpleNamespace(symbol=intent.symbol, strategy_id=intent.strategy_id, net_qty=-1)
        adapter.position_store = SimpleNamespace(positions={"p": held} if case == "reduce_close" else {})
    adapter.client.cancel_order = MagicMock()
    result = await adapter.execute_with_outcome(_make_cmd(intent), prepare_only=True)
    assert (result is True) is allowed
    ctl = np.zeros(dc.DC_WIDTH, dtype=np.int64)
    dc.publish_dispatch_control(ctl, 1, 1, NOW + 100, dc.DG_ALL)
    if not allowed or cancel and case != "sim":
        ctl[dc.DISPATCH_GATE_WORDS[gate]] = 0
    required = dc.DG_CANCEL if cancel else dc.DG_NEW
    assert dc.dispatch_control_allows(ctl, 1, NOW, required) is allowed
    adapter.client.place_order.assert_not_called()
    adapter.client.cancel_order.assert_not_called()


def test_gate_inventory_covers_adapter_preflight_conditions() -> None:
    import ast
    from pathlib import Path

    from hft_platform.hotpath.dispatch_control import DISPATCH_GATE_WORDS

    tree = ast.parse(Path("src/hft_platform/order/adapter.py").read_text())
    owner = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "OrderAdapter")
    methods = {node.name: node for node in owner.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    inventory = {
        "_order_mode_refusal": "order_mode",
        "_intent_reduces_position": "halt",
        "_position_conflict_refuses": "halt",
        "_is_strategy_halt_exempt": "halt",
        "_live_order_capacity_reached": "capacity",
        "_platform_degrade_allows": "degrade",
        "_validate_client": "client",
        "check_rate_limit": "rate",
        "_backpressure_blocks": "backpressure",
        "_is_cancel_inflight": "target",
        "_next_custom_field_token": "token",
        "_register_pending_fill": "correlation",
        "_resolve_broker_contract_code": "exchange",
        "_claim_capacity_release": "dedup",
        "_idempotency_key_is_live": "dedup",
        "_refuse_live_duplicate": "dedup",
    }
    bookkeeping = {
        "_dedup_commit",
        "_dispatch_to_api",
        "_emit_trace",
        "_enqueue_api",
        "_record_local_reject",
        "_record_queue_latency",
        "_refuse_at_live_order_capacity",
        "_reject_before_dispatch",
        "_send_dispatch_rejection",
        "_update_cb_metric",
        "_admission_release",
        "_track_live_order_intent",
        "execute_with_outcome",
        "reject_kernel_unsent",
    }
    calls = {
        node.func.attr
        for name in ("execute_with_outcome", "prepare_kernel_send")
        for node in ast.walk(methods[name])
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "self"
    }
    assert calls == set(inventory) | bookkeeping
    assert set(inventory.values()) <= set(DISPATCH_GATE_WORDS)
    conditional_owners = {
        node.attr
        for name in ("execute_with_outcome", "prepare_kernel_send")
        for branch in ast.walk(methods[name])
        if isinstance(branch, ast.If)
        for node in ast.walk(branch.test)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "self"
    }
    assert conditional_owners - calls == {
        "_dedup_store",
        "_storm_guard",
        "circuit_breaker",
        "running",
        "shadow_sink",
        "strategy_cb_mgr",
        "_cmd_created_ns_map",
        "_cmd_map_max_size",
        "client",
        "live_orders",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["registration", "mark_sent", "owner"])
async def test_direct_refuses_revoked_gate_after_registration_without_sdk(adapter, monkeypatch, stage) -> None:
    from hft_platform.hotpath.dispatch_control import DC_ALLOWED

    ticket = await adapter.prepare_kernel_send(_make_cmd(_make_intent()), 1)
    direct = make_direct(adapter, asyncio.get_running_loop())
    original = adapter.register_kernel_send
    validations = []

    def register(self, ticket):
        result = original(ticket)
        if stage == "registration":
            direct._ctl[DC_ALLOWED] = 0
        return result

    def validate(cmd):
        validations.append(cmd)
        return stage != "owner" or len(validations) == 1

    def sent(cmd):
        if stage == "mark_sent":
            direct._ctl[DC_ALLOWED] = 0
        return True

    monkeypatch.setattr(OrderAdapter, "register_kernel_send", register)
    direct._mark_sent = sent
    direct._validate = validate
    with pytest.raises(DispatchNotSent):
        direct.dispatch_row(ticket, np.zeros(L.CMD_WIDTH, dtype=np.int64))
    await asyncio.sleep(0)
    adapter.client.place_order.assert_not_called()


def test_unknown_stamped_guard_and_unknown_mask_fail_closed() -> None:
    from hft_platform.hotpath import dispatch_control as dc

    rig = Rig()
    rig.publish()
    rig.ring.slots[0, L.CMD_SG_STATE] = 99
    assert rig.consumer.step() == 1
    assert rig.builder.calls == 0
    ctl = np.zeros(dc.DC_WIDTH, dtype=np.int64)
    dc.publish_dispatch_control(ctl, 1, 1, NOW + 100, dc.DG_ALL)
    for required in (0, -1, dc.DG_ALL + 1):
        assert not dc.dispatch_control_allows(ctl, 1, NOW, required)


@pytest.mark.asyncio
async def test_rejected_second_cancel_keeps_first_inflight_marker(adapter) -> None:
    from hft_platform.contracts.strategy import IntentType

    original = _make_intent()
    target_key = f"{original.strategy_id}:1"
    adapter.live_orders[target_key] = object()
    adapter.client.cancel_order = MagicMock(return_value=True)
    first_cmd = _make_cmd(_make_intent(intent_id=2, intent_type=IntentType.CANCEL, target_order_id=target_key))
    second_cmd = _make_cmd(_make_intent(intent_id=3, intent_type=IntentType.CANCEL, target_order_id=target_key))
    first = await adapter.prepare_kernel_send(first_cmd, 1)
    second = await adapter.prepare_kernel_send(second_cmd, 1)
    assert first is not None and second is not None
    direct = make_direct(adapter, asyncio.get_running_loop())
    row = np.zeros(L.CMD_WIDTH, dtype=np.int64)
    direct.dispatch_row(first, row)
    with pytest.raises(DispatchNotSent, match="registration refused"):
        direct.dispatch_row(second, row)
    await asyncio.sleep(0)
    await asyncio.gather(*tuple(adapter._background_tasks))
    assert adapter._is_cancel_inflight(target_key)
    adapter.client.cancel_order.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_order", [None, False, 1])
async def test_direct_cancel_refuses_unavailable_callable_before_registration(
    adapter, monkeypatch, cancel_order
) -> None:
    from hft_platform.contracts.strategy import IntentType

    target_key = "test_strat:1"
    adapter.live_orders[target_key] = object()
    adapter.client.cancel_order = MagicMock()
    cmd = _make_cmd(_make_intent(intent_id=2, intent_type=IntentType.CANCEL, target_order_id=target_key))
    ticket = await adapter.prepare_kernel_send(cmd, 1)
    assert ticket is not None
    direct = make_direct(adapter, asyncio.get_running_loop())
    direct._cancel = cancel_order
    register = MagicMock(wraps=adapter.register_kernel_send)
    monkeypatch.setattr(OrderAdapter, "register_kernel_send", register)
    row = np.zeros(L.CMD_WIDTH, dtype=np.int64)
    with pytest.raises(DispatchNotSent, match="cancel client unavailable"):
        direct.dispatch_row(ticket, row)
    await asyncio.sleep(0)
    register.assert_not_called()
    adapter.client.cancel_order.assert_not_called()
    adapter.client.place_order.assert_not_called()
    assert row[L.CMD_SDK_TSC] == 0
    assert not adapter._is_cancel_inflight(target_key)


@pytest.mark.asyncio
@pytest.mark.parametrize("place_order", [None, False, 1])
async def test_direct_new_refuses_unavailable_callable_before_registration(adapter, monkeypatch, place_order) -> None:
    ticket = await adapter.prepare_kernel_send(_make_cmd(_make_intent()), 1)
    assert ticket is not None
    direct = make_direct(adapter, asyncio.get_running_loop())
    direct._place = place_order
    register = MagicMock(wraps=adapter.register_kernel_send)
    monkeypatch.setattr(OrderAdapter, "register_kernel_send", register)
    row = np.zeros(L.CMD_WIDTH, dtype=np.int64)
    with pytest.raises(DispatchNotSent, match="order client unavailable"):
        direct.dispatch_row(ticket, row)
    await asyncio.sleep(0)
    register.assert_not_called()
    adapter.client.place_order.assert_not_called()
    assert row[L.CMD_SDK_TSC] == 0
    assert not adapter.live_orders


@pytest.mark.asyncio
async def test_direct_cancel_uses_validated_callable_when_dispatch_attribute_changes(adapter, monkeypatch) -> None:
    from hft_platform.contracts.strategy import IntentType

    target_key = "test_strat:1"
    target = object()
    adapter.live_orders[target_key] = target
    adapter.client.cancel_order = MagicMock(return_value=True)
    cmd = _make_cmd(_make_intent(intent_id=2, intent_type=IntentType.CANCEL, target_order_id=target_key))
    ticket = await adapter.prepare_kernel_send(cmd, 1)
    assert ticket is not None
    direct = make_direct(adapter, asyncio.get_running_loop())
    original = adapter.register_kernel_send

    def register(self, ticket):
        direct._cancel = None
        return original(ticket)

    monkeypatch.setattr(OrderAdapter, "register_kernel_send", register)
    direct.dispatch_row(ticket, np.zeros(L.CMD_WIDTH, dtype=np.int64))
    await asyncio.sleep(0)
    await asyncio.gather(*tuple(adapter._background_tasks))
    adapter.client.cancel_order.assert_called_once_with(target)
    adapter.client.place_order.assert_not_called()
    assert adapter._is_cancel_inflight(target_key)


@pytest.mark.parametrize("case", ["market", "exchange", "duplicate"])
@pytest.mark.asyncio
async def test_late_preparation_refusals(adapter, case):
    cmd = _make_cmd(_make_intent(idempotency_key="late"))
    key = f"{cmd.intent.strategy_id}:1"

    def params(symbol):
        if case == "duplicate":
            adapter.live_orders[key] = existing
        return {"price_type": "MKT" if case == "market" else "LMT"}

    existing = object()
    adapter.metadata.order_params = params
    if case == "exchange":
        adapter.metadata.exchange = lambda symbol: ""
        adapter.client.get_exchange = lambda symbol: ""
    assert await adapter.prepare_kernel_send(cmd, 1) is None
    if case == "duplicate":
        assert adapter.live_orders[key] is existing
    adapter.client.place_order.assert_not_called()


@pytest.mark.asyncio
async def test_registration_expiry_and_no_broker_identity(adapter):
    cmd = _make_cmd(_make_intent(trace_id="trace", idempotency_key="unidentified"))
    ticket = await adapter.prepare_kernel_send(cmd, 1)
    key = f"{cmd.intent.strategy_id}:1"
    assert adapter._cmd_trace_id_map[key] == "trace"
    cmd.deadline_ns = 1
    assert not adapter.register_kernel_send(ticket)
    adapter.reject_kernel_unsent(cmd, ticket)
    adapter.client.place_order.assert_not_called()


@pytest.mark.asyncio
async def test_no_broker_ids_retains_fill_correlation(adapter):
    cmd = _make_cmd(_make_intent(idempotency_key="unknown"))
    assert await adapter.prepare_kernel_send(cmd, 1)
    await adapter._register_kernel_send(cmd, SimpleNamespace())
    assert adapter.peek_order_key_from_pending_candidates([cmd.intent.symbol], "Buy") == f"{cmd.intent.strategy_id}:1"


@pytest.mark.asyncio
async def test_cancel_target_disappears_or_is_busy(adapter, monkeypatch):
    from hft_platform.contracts.strategy import IntentType

    key = f"{_make_intent().strategy_id}:1"
    adapter.live_orders[key] = object()
    adapter.client.cancel_order = MagicMock()
    cmd = _make_cmd(_make_intent(intent_type=IntentType.CANCEL, target_order_id=key, intent_id=2))
    ticket = await adapter.prepare_kernel_send(cmd, 1)
    assert adapter.register_kernel_send(ticket)
    assert await adapter.prepare_kernel_send(cmd, 1) is None
    adapter.reject_kernel_unsent(cmd, ticket)
    assert not adapter._is_cancel_inflight(key)
    adapter.live_orders.pop(key)
    watch = MagicMock()
    monkeypatch.setattr(OrderAdapter, "_watch_cancel", watch)
    await adapter._register_kernel_send(cmd, None)
    watch.assert_not_called()


def test_cancel_side_ignores_stale_mapping_and_other_rows(adapter):
    from hft_platform.order.kernel_dispatch import LoopCancelSide

    original = _make_intent()
    adapter._track_live_order_intent("gone", original, original.side)
    adapter.cancel_kernel_side(original.strategy_id, original.symbol, L.SIDE_BUY)
    assert not adapter._background_tasks
    with pytest.raises(ValueError, match="unknown kernel"):
        adapter.cancel_kernel_side(original.strategy_id, original.symbol, -1)
    loop = MagicMock()
    handler = LoopCancelSide(loop, adapter, [original.symbol], original.strategy_id)
    row = np.zeros(L.CMD_WIDTH, dtype=np.int64)
    row[L.CMD_KIND] = L.OP_NEW
    handler(row)
    loop.call_soon_threadsafe.assert_not_called()


def test_cancelled_registration_disables_orders(adapter):
    task = MagicMock()
    task.cancelled.return_value = True
    adapter._background_tasks.add(task)
    adapter._kernel_registration_done(task)
    assert task not in adapter._background_tasks and adapter._order_mode == "disabled"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case,reason",
    [
        ("kind", "unsupported"),
        ("epoch", "epoch changed"),
        ("mark", "did not confirm"),
        ("revoked", "revoked during mark_sent"),
    ],
)
async def test_direct_registration_fences(adapter, case, reason):
    cmd = _make_cmd(_make_intent(idempotency_key="dispatch"))
    ticket = await adapter.prepare_kernel_send(cmd, 1)
    if case == "kind":
        cmd.intent.intent_type = 999
    if case == "epoch":
        ticket.epoch += 1
    direct = make_direct(
        adapter,
        asyncio.get_running_loop(),
        mark_sent=lambda c: case != "mark",
        validate=MagicMock(side_effect=[True, True, case != "revoked"]),
    )
    with pytest.raises(DispatchNotSent, match=reason):
        direct.dispatch_row(ticket, np.zeros(L.CMD_WIDTH, dtype=np.int64))
    await asyncio.sleep(0)
    adapter.client.place_order.assert_not_called()


def test_expired_cross_thread_registration_never_registers(adapter, monkeypatch):
    from concurrent.futures import Future

    from hft_platform.order import kernel_dispatch

    loop = MagicMock()
    with pytest.raises(ValueError, match="control"):
        DirectDispatcher(adapter.client, adapter, loop, np.zeros(1), time.monotonic_ns, bool)
    direct = make_direct(adapter, loop)
    register = MagicMock()
    monkeypatch.setattr(OrderAdapter, "register_kernel_send", register)
    future = Future()
    monkeypatch.setattr(future, "result", MagicMock(side_effect=TimeoutError))
    monkeypatch.setattr(kernel_dispatch, "Future", lambda: future)
    assert not direct._register_before_send(PreparedKernelSend(_make_cmd(_make_intent()), {}, 1))
    loop.call_soon_threadsafe.call_args.args[0]()
    assert future.cancelled()
    register.assert_not_called()
