"""The compiled kernel's position-conflict stop and its HALT / reduce-only closing limit.

Subject: risk_decide_new, emit_intents, RiskPublisher, CloseLimitFeed, CommandConsumer and the enforce
dispatch of HotpathAssembly, joined as in production. Reference: the Python order path on the same books,
a real StormGuard, SharedAdmission and OrderAdapter. Only the broker call is fake.
"""

from __future__ import annotations

import asyncio
import random
import threading
import time
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hft_platform.contracts.family_resolver import ContractFamilyResolver
from hft_platform.contracts.strategy import TIF, IntentType, OrderCommand, OrderIntent, Side, StormGuardState
from hft_platform.execution.positions import Position
from hft_platform.hotpath import assembly as asm
from hft_platform.hotpath import control as control_mod
from hft_platform.hotpath import risk as hr
from hft_platform.hotpath.close_limits import CloseLimitFeed, CloseLimits
from hft_platform.hotpath.control import RiskPublisher, UnsupportedRiskConfigError
from hft_platform.hotpath.layout import CMD_KIND, CMD_REASON, OP_NEW, OP_REJECT
from hft_platform.order import adapter as adapter_mod
from hft_platform.order.adapter import OrderAdapter
from hft_platform.order.command_consumer import V_ABORT_CONFLICT, V_GO, CommandConsumer
from hft_platform.risk import admission as adm
from hft_platform.risk.pending_exposure import ExposureError
from hft_platform.risk.storm_guard import StormGuard
from tests.unit.hotpath import test_hotpath_risk_parity as base
from tests.unit.hotpath.test_hotpath_assembly_paths import FakeIngress, FakeStrategy

pytestmark = pytest.mark.timeout(func_only=True)

A = base.SID
B = base.OTHER_SID
SYMBOL = "TMFI6"
PRICE = 10_000
MAX_AGE_NS = 60_000_000_000
BUY, SELL = int(Side.BUY), int(Side.SELL)


class Degrade:
    """Platform reduce-only switch with the two questions OrderAdapter asks it."""

    def __init__(self) -> None:
        self.reduce_only_active = False

    def reference_net_qty_after_fills(self, _symbol: str, _local_net: int) -> None:
        return None

    def allow_intent(self, **_fields: object) -> bool:
        return True


class World:
    """One account, strategy A in the kernel, strategy B on the Python path, one fake broker."""

    def __init__(self, rig, adapter: OrderAdapter) -> None:
        self.rig = rig
        self.guard, self.hp, self.engine = rig.sg, rig.hp, rig.engine
        self.adapter = adapter
        self.degrade = adapter.platform_degrade_controller = Degrade()
        self.working: dict[str, list] = {}
        self.sent: list[tuple[str, int, int]] = []
        self.next_id = 0
        self.gate = None
        rig.reset_python_state(base.Case())
        rig.store.net_qty_for_symbol = self.net
        self.guard.set_position_provider(self.net)
        self.shared = adm.bind_risk_engine(self.engine, lambda: "acct")
        adapter.position_store = rig.store
        adapter._storm_guard = self.guard
        adapter.set_admission(self.shared)
        adapter._call_api = self._call_api
        self.assembly = asm.HotpathAssembly(
            asm.HotpathConfig(mode="enforce"),
            strategy=FakeStrategy(),
            r47_params={},
            family_resolver=ContractFamilyResolver(),
            price_scale=lambda _symbol: 10_000,
        )
        self.assembly.bind_runtime(self.engine, rig.store, adapter)
        self.feed = self.assembly._close_feed = self.assembly._new_close_feed((SYMBOL,))
        rig.pub.stop()
        self.pub = RiskPublisher(self.hp, self.engine, A, max_age_ns=MAX_AGE_NS, close_limits=self.feed)
        self.consumer: CommandConsumer | None = None

    def net(self, symbol: str, strategy_id: str | None = None) -> int:
        return sum(
            pos.net_qty
            for pos in self.rig.store.positions.values()
            if pos.symbol == symbol and strategy_id in (None, pos.strategy_id)
        )

    def hold(self, **lots: int) -> None:
        self.rig.store.positions.clear()
        for name, strategy in (("a", A), ("b", B)):
            self.rig.store.positions[strategy] = Position("acct", strategy, SYMBOL, net_qty=lots.get(name, 0))

    @property
    def held(self) -> bool:
        return self.degrade.reduce_only_active or self.guard.state == StormGuardState.HALT

    def room(self, strategy: str, side: int) -> int:
        """The rule itself, from the test's own record of what is working at the broker."""
        sign = 1 if side == SELL else -1

        def left(owner: str | None) -> int:
            used = sum(order[2] for order in self.working.values() if order[1] == side and owner in (None, order[0]))
            return max(0, sign * self.net(SYMBOL, owner)) - used

        return min(left(strategy), left(None))

    async def _call_api(self, op, _fn, *_args, intent=None, before_send=None, **kwargs):
        if op != "place_order":
            return {"seq_no": "C"}
        if self.gate is not None:
            await self.gate.wait()
        if before_send is not None and await before_send() is not True:
            return adapter_mod._ADMISSION_REFUSED
        assert self.guard.position_conflict is False, "an order left while the books disagree"
        if self.held:
            room = self.room(intent.strategy_id, int(intent.side))
            assert kwargs["qty"] <= room, f"sent {kwargs['qty']} lots with room for {room}"
        self.working[f"{intent.strategy_id}:{intent.intent_id}"] = [intent.strategy_id, int(intent.side), intent.qty]
        self.sent.append((intent.strategy_id, int(intent.side), intent.qty))
        return {"seq_no": f"S{len(self.sent)}"}

    def start(self) -> None:
        """Bind the running loop, the consumer and the stack the dispatcher reads."""
        self.assembly._loop = asyncio.get_running_loop()
        kwargs, _dispatcher, aborts, others = self.assembly._consumer_kwargs(tuple(self.hp.symbol_ids), self.hp)
        self.consumer = CommandConsumer.from_engine(self.hp, **kwargs)
        self.assembly.stack = asm.HotpathStack(
            tuple(self.hp.symbol_ids),
            self.hp,
            self.consumer,
            None,
            aborts,
            others,
            self.pub,
            FakeIngress(),
            MagicMock(ready=True),
        )

    def beat(self) -> None:
        self.rig.clock.mono = time.monotonic_ns()
        errors = self.pub.errors
        self.pub.publish()
        assert self.pub.errors == errors
        self.hp.drain(0)
        self.hp.ctl[hr.K_TRADING_ENABLED] = 1

    async def publish(self) -> None:
        """One cycle asks the loop for the room, the loop answers, the next cycle publishes it."""
        self.beat()
        await self.settle()
        self.beat()

    async def settle(self) -> None:
        for _ in range(3):
            await asyncio.sleep(0)
        if self.gate is None:
            while self.assembly._dispatch_tasks:
                await asyncio.sleep(0)
            await asyncio.sleep(0)

    def decide(self, side: int, qty: int = 1) -> int:
        self.rig.clock.mono = time.monotonic_ns()
        s = self.hp.symbol_ids[SYMBOL]
        wall, mono = self.rig.clock.wall, self.rig.clock.mono
        return int(hr.risk_decide_new(self.hp.ctl, self.hp.rk, s, side, PRICE, qty, wall, mono, 0, 0)[0])

    def emit(self, side: int, qty: int = 1) -> int:
        """Let the kernel decide one NEW and leave its row in the ring; the reason code, R_OK for a NEW."""
        self.rig.clock.mono = time.monotonic_ns()
        case = base.Case(sym=SYMBOL, side=side, price=PRICE, qty=qty)
        ring = self.hp.cmds
        tail, waiting = ring.tail(), ring.head() - ring.tail()
        ring.cursors[base.TAIL] = ring.head()
        row = self.rig.emit(self.hp.symbol_ids[SYMBOL], case, self.rig.clock.wall, self.rig.clock.mono)
        if waiting or int(row[CMD_KIND]) == OP_NEW:
            ring.cursors[base.TAIL] = tail
        if int(row[CMD_KIND]) == OP_NEW:
            return hr.R_OK
        assert int(row[CMD_KIND]) == OP_REJECT
        return int(row[CMD_REASON])

    async def send(self, side: int, qty: int = 1) -> tuple[int, int]:
        """Kernel, consumer and dispatch for one NEW: (kernel code, orders the broker received)."""
        before = len(self.sent)
        code = self.emit(side, qty)
        while self.hp.cmds.tail() < self.hp.cmds.head():
            self.consumer.step()
        await self.settle()
        return code, len(self.sent) - before

    def python_cmd(self, strategy: str, side: int, qty: int = 1) -> OrderCommand:
        self.next_id += 1
        intent = OrderIntent(
            self.next_id, strategy, SYMBOL, IntentType.NEW, Side(side), PRICE, qty, TIF.LIMIT, idempotency_key=""
        )
        return OrderCommand(self.next_id, intent, 2**62, StormGuardState.NORMAL)

    def python_allows(self, side: int, qty: int) -> bool:
        """What StormGuard, OrderAdapter and SharedAdmission answer for the same order of strategy A."""
        cmd = self.python_cmd(A, side, qty)
        if not self.guard.validate(cmd.intent)[0] or not self.adapter._platform_degrade_allows(cmd.intent):
            return False
        admitted = self.shared.admit(cmd)[0]
        if admitted:
            assert self.shared.release(cmd)
        return admitted

    async def python_send(self, strategy: str, side: int, qty: int) -> None:
        cmd = self.python_cmd(strategy, side, qty)
        if self.shared.admit(cmd)[0]:
            await self.adapter.execute_with_outcome(cmd)

    def fill(self, key: str, qty: int) -> None:
        strategy, side, left = self.working[key]
        self.rig.store.positions[strategy].net_qty += qty if side == BUY else -qty
        self.adapter._record_fill_ledger(key, qty)
        self.working[key][2] = left - qty
        cmd_id = self.shared.cmd_id_for(key)
        self.shared.fill_applied(cmd_id, self.adapter.filled_qty_for(key))
        if left == qty:
            self.end(key)

    def end(self, key: str) -> None:
        del self.working[key]
        cmd_id = self.shared.cmd_id_for(key)
        if cmd_id is not None:
            self.shared.terminal(cmd_id, self.adapter.filled_qty_for(key))
        self.adapter.live_orders.pop(key, None)
        self.adapter._untrack_live_order_intent(key)


@pytest.fixture(scope="module")
def decision_entry_points(compiled_kernels) -> None:
    """Build the entry points only this file calls from Python, outside the per-test timeout."""
    ctl, rk = hr.new_control(1)
    hr.risk_decide_new(ctl, rk, 0, SELL, PRICE, 1, 1, 1, 0, 0)
    hr.p5_post_approve_code(ctl, rk, 0, SELL, 1, hr.SG_NORMAL)


@pytest.fixture
def world(tmp_path, monkeypatch, decision_entry_points):
    config = tmp_path / "order.yaml"
    config.write_text("circuit_breaker:\n  threshold: 5\n", encoding="utf-8")
    monkeypatch.setenv("HFT_ORDER_MODE", "sim")
    monkeypatch.setenv("HFT_ORDER_ID_MAP_PERSIST_PATH", str(tmp_path / "ids.jsonl"))
    monkeypatch.setattr(OrderAdapter, "check_rate_limit", lambda _self: True)
    monkeypatch.setattr(OrderAdapter, "_validate_client", lambda _self, _intent: True)
    with pytest.MonkeyPatch.context() as mp, patch("hft_platform.order.adapter.get_dlq", return_value=AsyncMock()):
        base.hermetic_env(mp)
        rig = base.Rig("prod_tuned", base.config_for("prod_tuned", tmp_path), mp)
        client = MagicMock(mode="simulation", activate_ca=False)
        client.get_exchange.return_value = "TAIFEX"
        adapter = OrderAdapter(str(config), asyncio.Queue(), client)
        adapter._broker_codec = MagicMock()
        adapter._metadata = SimpleNamespace(price_scale=lambda _s: 10_000)
        adapter.price_codec = SimpleNamespace(descale=lambda _s, price: price / 10_000)
        adapter.per_symbol_rate_limiter = MagicMock()
        adapter._reject_before_dispatch = AsyncMock()
        adapter.running = False
        built = World(rig, adapter)
        yield built
        built.pub.stop()


def word(world: World, k: int) -> int:
    return int(world.hp.ctl[k])


def test_the_new_reason_codes_carry_the_text_the_python_path_refuses_with():
    assert (hr.R_POSITION_CONFLICT, hr.R_CONFLICT_SYNC, hr.R_CLOSE_LIMIT, hr.R_REDUCE_ONLY) == (43, 44, 45, 46)
    guard = StormGuard()
    guard.set_position_conflict("sample", True)
    intent = OrderIntent(1, A, SYMBOL, IntentType.NEW, Side.SELL, PRICE, 1)
    assert guard.validate(intent) == (False, hr.REASON_TEXT[hr.R_POSITION_CONFLICT])
    assert hr.REASON_TEXT[hr.R_CLOSE_LIMIT] == adm.R_PENDING_LIMIT
    assert hr.REASON_TEXT[hr.R_REDUCE_ONLY] == "platform_reduce_only"
    assert len(set(hr.REASON_TEXT)) == len(hr.REASON_TEXT)
    words = [v for k, v in vars(hr).items() if k.startswith("K_") and k != "K_WIDTH"]
    assert len(words) == len(set(words)) and max(words) < hr.K_WIDTH


@pytest.mark.parametrize("exempt", [False, True])
@pytest.mark.parametrize("source", ["sample", "reconciliation_hold"])
def test_a_conflict_stops_new_orders_before_any_halt_is_latched_and_without_a_publish(world, source, exempt):
    def conflict(active: bool) -> None:
        if source == "sample":
            world.guard.set_position_conflict(source, active)
        else:
            world.guard.set_reconciliation_hold(active)

    world.hold(a=1)
    if exempt:
        world.guard.grant_halt_exemption(A)
    world.beat()
    assert world.decide(SELL) == hr.R_OK
    conflict(True)
    assert world.guard.state == StormGuardState.NORMAL
    assert world.decide(SELL) == world.decide(BUY) == hr.R_POSITION_CONFLICT
    assert world.emit(SELL) == hr.R_POSITION_CONFLICT
    world.beat()
    assert world.decide(SELL) == hr.R_POSITION_CONFLICT
    conflict(False)
    assert world.decide(SELL) == hr.R_OK


def test_one_source_clearing_keeps_the_kernel_stopped_while_another_still_disagrees(world):
    world.beat()
    world.guard.set_position_conflict("latch", True)
    world.guard.set_position_conflict("sample", True)
    world.guard.set_position_conflict("sample", False)
    assert world.decide(BUY) == hr.R_POSITION_CONFLICT


@pytest.mark.asyncio
async def test_a_conflict_after_the_row_was_published_aborts_it_in_the_consumer(world):
    world.hold(a=1)
    world.start()
    world.beat()
    assert world.emit(SELL) == hr.R_OK
    world.guard.set_position_conflict("sample", True)
    assert world.consumer.step() == V_ABORT_CONFLICT
    await world.settle()
    assert world.sent == [] and world.consumer.stats()["aborted_conflict"] == 1
    assert len(world.shared) == 0


@pytest.mark.parametrize("fault", [False, True])
@pytest.mark.asyncio
async def test_a_conflict_after_the_consumer_handed_the_order_over_stops_it_on_the_loop(world, fault):
    world.hold(a=1)
    world.start()
    world.beat()
    assert world.emit(SELL) == hr.R_OK
    assert world.consumer.step() == V_GO
    if fault:
        world.pub._on_conflict_sink_failed(True)
    else:
        world.guard.set_position_conflict("sample", True)
    await world.settle()
    assert world.sent == [] and len(world.shared) == 0


@pytest.mark.asyncio
async def test_a_conflict_while_the_order_waits_for_the_broker_guard_stops_it_before_the_sdk(world):
    world.hold(a=1)
    world.start()
    world.beat()
    world.gate = asyncio.Event()
    assert world.emit(SELL) == hr.R_OK
    assert world.consumer.step() == V_GO
    await world.settle()
    assert len(world.shared) == 1
    world.guard.set_position_conflict("sample", True)
    world.gate.set()
    world.gate = None
    await world.settle()
    assert world.sent == [] and len(world.shared) == 0


def test_the_last_look_before_publishing_a_row_sees_a_conflict_and_a_halt_raised_since_the_decision(world):
    world.hold(a=1)
    world.beat()
    ctl, rk, s = world.hp.ctl, world.hp.rk, world.hp.symbol_ids[SYMBOL]
    assert world.decide(SELL) == hr.R_OK
    assert hr.p5_post_approve_code(ctl, rk, s, SELL, 1, hr.SG_NORMAL) == hr.R_OK
    world.guard.set_position_conflict("sample", True)
    assert hr.p5_post_approve_code(ctl, rk, s, SELL, 1, hr.SG_NORMAL) == hr.R_POSITION_CONFLICT
    world.guard.set_position_conflict("sample", False)
    world.guard.trigger_halt("test")
    assert hr.p5_post_approve_code(ctl, rk, s, BUY, 1, hr.SG_HALT) == hr.R_HALT_POST_APPROVE
    assert hr.p5_post_approve_code(ctl, rk, s, SELL, 1, hr.SG_HALT) == hr.R_CLOSE_LIMIT


def test_a_publish_cycle_that_read_no_conflict_cannot_write_it_back_over_a_new_one(world, monkeypatch):
    """The conflict is raised on another thread while the cycle holds StormGuard's lock, so it lands last."""
    world.beat()
    raised = threading.Event()

    def conflict() -> None:
        world.guard.set_position_conflict("sample", True)
        raised.set()

    worker = threading.Thread(target=conflict)
    real = control_mod._store_word

    def store(ctl, k, value):
        if k == hr.K_POSITION_CONFLICT and not worker.is_alive() and not raised.is_set():
            worker.start()
            raised.wait(0.05)
        real(ctl, k, value)

    monkeypatch.setattr(control_mod, "_store_word", store)
    world.pub.publish()
    worker.join(5)
    assert raised.is_set()
    assert word(world, hr.K_POSITION_CONFLICT) == 1
    assert world.decide(BUY) == hr.R_POSITION_CONFLICT


def test_a_conflict_sink_that_fails_rejects_new_until_the_next_good_cycle(world, monkeypatch):
    world.hold(a=1)
    world.beat()
    real = control_mod._store_word

    def failing(ctl, k, value):
        if k == hr.K_POSITION_CONFLICT:
            raise OSError("store failed")
        real(ctl, k, value)

    with monkeypatch.context() as broken:
        broken.setattr(control_mod, "_store_word", failing)
        world.guard.set_position_conflict("sample", True)
        assert world.guard.position_conflict is True
        assert word(world, hr.K_POSITION_CONFLICT) == 0
        assert word(world, hr.K_EXEMPT_SYNC_FAULT) == hr.SYNC_FAULT_CONFLICT
        assert world.decide(SELL) == hr.R_CONFLICT_SYNC
        world.pub.publish()
        assert world.decide(SELL) == hr.R_CONFLICT_SYNC, "a cycle that failed proves nothing"
    world.beat()
    assert word(world, hr.K_EXEMPT_SYNC_FAULT) == 0
    assert world.decide(SELL) == hr.R_POSITION_CONFLICT
    world.guard.set_position_conflict("sample", False)
    assert world.decide(SELL) == hr.R_OK


def test_a_broken_sink_neither_undoes_the_conflict_nor_hides_it_from_the_others():
    guard = StormGuard()
    seen: list[tuple[str, bool]] = []

    def broken(_conflict: bool) -> None:
        raise OSError("sink failed")

    guard.add_position_conflict_sink(broken, broken)
    guard.add_position_conflict_sink(broken, lambda conflict: seen.append(("failure", conflict)))
    remove = guard.add_position_conflict_sink(lambda conflict: seen.append(("sink", conflict)), broken)
    assert seen == [("failure", False), ("failure", False), ("sink", False)]
    seen.clear()
    guard.set_position_conflict("sample", True)
    assert guard.position_conflict is True
    assert seen == [("failure", True), ("sink", True)]
    remove()
    seen.clear()
    guard.set_position_conflict("sample", False)
    assert seen == [("failure", False)]


def test_a_publisher_refuses_a_stormguard_without_a_conflict_sink(world):
    world.engine.storm_guard = SimpleNamespace(
        broker_silence_ns=lambda: 0, set_state_sink=lambda _s: None, set_halt_exempt_sink=lambda _s: None
    )
    with pytest.raises(UnsupportedRiskConfigError, match="position-conflict sink"):
        RiskPublisher(world.hp, world.engine, A)


@pytest.mark.asyncio
async def test_a_plus_two_b_minus_one_lets_only_one_of_two_closes_leave(world):
    world.hold(a=2, b=-1)
    world.start()
    world.degrade.reduce_only_active = True
    await world.publish()
    assert world.emit(SELL) == hr.R_OK
    assert world.emit(SELL) == hr.R_REDUCE_ONLY, "the first close is in the ring and not in the published room"
    world.consumer.step()
    await world.settle()
    assert world.sent == [(A, SELL, 1)]
    assert world.decide(SELL) == hr.R_REDUCE_ONLY
    await world.publish()
    assert world.decide(SELL) == hr.R_REDUCE_ONLY, "the first close is working and uses the account's only lot"
    key = next(iter(world.working))
    world.fill(key, 1)
    await world.publish()
    assert world.net(SYMBOL) == 0 and world.decide(SELL) == hr.R_REDUCE_ONLY
    world.rig.store.positions[B].net_qty = 0
    await world.publish()
    assert await world.send(SELL) == (hr.R_OK, 1)


@pytest.mark.asyncio
async def test_a_close_for_two_lots_is_refused_and_a_dead_close_gives_its_lot_back(world):
    world.hold(a=2, b=-1)
    world.start()
    world.degrade.reduce_only_active = True
    await world.publish()
    assert world.decide(SELL, 2) == hr.R_REDUCE_ONLY
    assert await world.send(SELL) == (hr.R_OK, 1)
    world.end(next(iter(world.working)))
    await world.publish()
    assert world.decide(SELL) == hr.R_OK


@pytest.mark.asyncio
async def test_a_short_account_is_held_to_its_lots_too(world):
    world.hold(a=-2, b=1)
    world.start()
    world.degrade.reduce_only_active = True
    await world.publish()
    assert (world.decide(BUY), world.decide(BUY, 2), world.decide(SELL)) == (
        hr.R_OK,
        hr.R_REDUCE_ONLY,
        hr.R_POSITION_LIMIT,
    )
    assert await world.send(BUY) == (hr.R_OK, 1)
    await world.publish()
    assert world.decide(BUY) == hr.R_REDUCE_ONLY


@pytest.mark.parametrize("lots", [0, 1, -1])
@pytest.mark.asyncio
async def test_reduce_only_refuses_the_side_that_opens_or_adds(world, lots):
    world.hold(a=lots)
    world.start()
    world.beat()
    assert world.decide(BUY) == world.decide(SELL) == hr.R_OK
    world.degrade.reduce_only_active = True
    await world.publish()
    assert world.decide(BUY) == (hr.R_OK if lots < 0 else hr.R_REDUCE_ONLY)
    assert world.decide(SELL) == (hr.R_OK if lots > 0 else hr.R_REDUCE_ONLY)


@pytest.mark.asyncio
async def test_halt_holds_a_close_to_the_account_unless_the_strategy_is_exempt(world):
    world.hold(a=2, b=-1)
    world.start()
    world.guard.trigger_halt("test")
    await world.publish()
    assert world.decide(SELL) == hr.R_OK
    assert world.decide(SELL, 2) == hr.R_CLOSE_LIMIT
    assert world.emit(SELL) == hr.R_OK
    assert world.emit(SELL) == hr.R_CLOSE_LIMIT
    world.guard.grant_halt_exemption(A)
    world.beat()
    assert world.decide(SELL, 2) == hr.R_OK
    world.degrade.reduce_only_active = True
    await world.publish()
    assert world.decide(SELL, 2) == hr.R_REDUCE_ONLY, "platform reduce-only knows no exemption"


@pytest.mark.asyncio
async def test_a_close_is_refused_while_the_room_is_missing_old_or_not_known(world):
    world.hold(a=1)
    world.degrade.reduce_only_active = True
    world.beat()
    assert world.decide(SELL) == hr.R_REDUCE_ONLY, "no loop yet, so nobody computed the room"
    world.start()
    world.beat()
    assert world.decide(SELL) == hr.R_REDUCE_ONLY, "asked, not answered"
    await world.publish()
    assert world.decide(SELL) == hr.R_OK
    old = world.feed._answer
    world.feed._requested = True
    world.feed._answer = old._replace(taken_mono_ns=old.taken_mono_ns - 2 * MAX_AGE_NS)
    world.beat()
    assert world.decide(SELL) == hr.R_REDUCE_ONLY, "the answer is older than the publisher's age limit"
    world.feed._requested = False
    world.engine.attach_admission(None)
    await world.publish()
    assert world.feed._answer is None and world.decide(SELL) == hr.R_REDUCE_ONLY
    world.engine.attach_admission(world.shared)
    await world.publish()
    assert world.decide(SELL) == hr.R_OK
    stale = word(world, hr.K_PUBLISH_MONO)
    world.hp.ctl[hr.K_PUBLISH_MONO] = stale - 2 * MAX_AGE_NS
    assert world.decide(SELL) == hr.R_STALE_CONTROL


def test_without_a_feed_a_held_close_is_refused_and_a_normal_order_is_not(world):
    world.hold(a=1)
    world.pub.close_limits = None
    world.beat()
    assert world.decide(SELL) == hr.R_OK
    world.guard.trigger_halt("test")
    world.beat()
    assert world.decide(SELL) == hr.R_CLOSE_LIMIT


@pytest.mark.asyncio
async def test_the_room_is_withdrawn_when_the_hold_ends(world):
    world.hold(a=1)
    world.start()
    world.degrade.reduce_only_active = True
    await world.publish()
    s = world.hp.symbol_ids[SYMBOL]
    assert int(world.hp.rk[s, hr.RK_CLOSE_ROOM]) == 1
    world.degrade.reduce_only_active = False
    world.beat()
    assert (int(world.hp.rk[s, hr.RK_CLOSE_ROOM]), word(world, hr.K_REDUCE_ONLY)) == (0, 0)


def _feed(rooms=(1, 0), loop=None) -> CloseLimitFeed:
    book = SimpleNamespace(
        close_room=lambda _symbol, _strategy, side: rooms[0] if side == Side.SELL else rooms[1],
        platform_degrade_controller=None,
    )
    return CloseLimitFeed((SYMBOL,), A, book, lambda: book, lambda: loop)


def test_the_ack_stops_below_the_oldest_command_whose_dispatch_has_not_ended():
    feed = _feed()

    def ack() -> int:
        feed.refresh()
        return feed._answer.ack

    assert ack() == 0
    feed.scheduled(4)
    feed.settled(5)
    assert ack() == 3, "command 5 was aborted while command 4 is not in the ledger yet"
    feed.scheduled(6)
    feed.settled(4)
    assert ack() == 5
    feed.settled(6)
    assert ack() == 6
    feed.scheduled(7)
    feed.settle_through(8)
    assert ack() == 8


@pytest.mark.parametrize(("rooms", "signed"), [((2, 0), 2), ((0, 3), -3), ((0, 0), 0)])
def test_the_room_is_signed_by_the_side_that_closes(rooms, signed):
    feed = _feed(rooms)
    feed.refresh()
    assert feed._answer.rooms == {SYMBOL: signed}


def test_a_loop_that_refuses_the_request_leaves_no_answer_and_is_asked_again():
    loop = MagicMock()
    loop.call_soon_threadsafe.side_effect = RuntimeError("Event loop is closed")
    feed = _feed(loop=loop)
    assert feed.read(1, 10) is None and feed.read(1, 10) is None
    assert loop.call_soon_threadsafe.call_count == 2
    feed._answer = CloseLimits(5, 0, {})
    assert feed.read(15, 10) is feed._answer and feed.read(16, 10) is None


@pytest.mark.parametrize(
    ("controller", "active"),
    [
        (None, False),
        (SimpleNamespace(reduce_only_active=False), False),
        (SimpleNamespace(reduce_only_active=True), True),
        (SimpleNamespace(reduce_only_active=None), True),
        (SimpleNamespace(), True),
    ],
)
def test_a_controller_that_does_not_answer_false_counts_as_reduce_only(controller, active):
    feed = _feed()
    feed._adapter.platform_degrade_controller = controller
    assert feed.reduce_only() is active


def test_the_admission_room_is_zero_without_a_journal_and_unknown_for_a_position_that_is_no_integer():
    lots = {"net": 2, "account": 1}
    shared = adm.SharedAdmission(
        lambda: "acct",
        lambda *_: lots["net"],
        lambda _s: 9,
        lambda _s: True,
        account_position_provider=lambda _symbol: lots["account"],
    )
    assert (shared.close_room(SYMBOL, A, Side.SELL), shared.close_room(SYMBOL, A, Side.BUY)) == (1, 0)
    lots["account"] = True
    with pytest.raises(TypeError, match="not an integer"):
        shared.close_room(SYMBOL, A, Side.SELL)
    lots["account"] = 1
    with pytest.raises(ExposureError):
        shared._backend._fault(("acct", SYMBOL), "test")
    assert shared.close_room(SYMBOL, A, Side.SELL) == 0, "admit refuses every order of a frozen symbol"
    assert shared.close_room("OTHER", A, Side.SELL) == 1
    shared._journal_failed = True
    assert shared.close_room("OTHER", A, Side.SELL) == 0
    alone = adm.SharedAdmission(lambda: "acct", lambda *_: -2, lambda _s: 9, lambda _s: True)
    assert alone.close_room(SYMBOL, A, Side.BUY) == 2


def test_the_admission_room_counts_the_closes_of_every_strategy_of_the_account():
    lots = {A: 3, B: 1}
    shared = adm.SharedAdmission(
        lambda: "acct",
        lambda _symbol, strategy: lots[strategy],
        lambda _s: 9,
        lambda _s: True,
        account_position_provider=lambda _symbol: sum(lots.values()) - 1,
    )
    assert shared.close_room(SYMBOL, A, Side.SELL) == 3
    intent = OrderIntent(1, B, SYMBOL, IntentType.NEW, Side.SELL, PRICE, 1)
    assert shared.admit(OrderCommand(1, intent, 2**62, StormGuardState.NORMAL)) == (True, "OK")
    assert shared.close_room(SYMBOL, A, Side.SELL) == 2


def test_shadow_has_no_feed_and_a_new_stack_ignores_commands_of_the_old_one(world):
    shadow = asm.HotpathAssembly(
        asm.HotpathConfig(mode="shadow"),
        strategy=FakeStrategy(),
        r47_params={},
        family_resolver=ContractFamilyResolver(),
        price_scale=lambda _symbol: 10_000,
    )
    shadow.order_adapter = world.adapter
    assert shadow._new_close_feed((SYMBOL,)) is None
    old = world.assembly.arm_generation
    feed = world.assembly._new_close_feed((SYMBOL,))
    assert feed.generation == world.assembly.arm_generation > old


@pytest.mark.asyncio
async def test_a_recovery_settles_commands_whose_outcome_never_reached_the_feed(world, monkeypatch):
    world.hold(a=1)
    world.start()
    world.degrade.reduce_only_active = True
    await world.publish()
    assert world.emit(SELL) == hr.R_OK
    world.hp.cmds.cursors[base.TAIL] = world.hp.cmds.head()
    await world.publish()
    assert world.decide(SELL) == hr.R_REDUCE_ONLY, "a lost command may still be counted by nobody"
    monkeypatch.setattr("hft_platform.hotpath.snapshot.seed_strategy", lambda *_a: None)
    world.assembly._mismatch_pending = True
    world.consumer.start = lambda: None
    assert await world.assembly.prepare_recovery() is True
    await world.publish()
    assert world.decide(SELL) == hr.R_OK


@pytest.mark.parametrize("change", ["none", "conflict", "reduce_only_over_the_account", "halt_with_room"])
@pytest.mark.asyncio
async def test_a_prepared_kernel_send_is_rechecked_when_it_registers(world, change):
    """The seam DirectDispatcher uses; production does not build it."""
    world.hold(a=2, b=-1)
    world.adapter._metadata = SimpleNamespace(exchange=lambda _s: "TAIFEX", price_scale=lambda _s: 10_000)
    first = world.python_cmd(A, SELL, 1)
    ticket = await world.adapter.prepare_kernel_send(first, 1)
    assert ticket is not None
    if change == "conflict":
        world.guard.set_position_conflict("sample", True)
    elif change == "reduce_only_over_the_account":
        assert await world.adapter.prepare_kernel_send(world.python_cmd(A, SELL, 1), 1) is not None
        world.degrade.reduce_only_active = True
    elif change == "halt_with_room":
        world.guard.trigger_halt("test")
    assert world.adapter.register_kernel_send(ticket) is (change in ("none", "halt_with_room"))


async def _history(world: World, seed: int, tally: Counter) -> None:
    """Random orders, fills, cancels, holds, conflicts and skipped publish cycles.

    World._call_api checks every order the broker receives against the test's own record. Here, a NEW the
    kernel lets through while a hold is on and nothing moved since the last cycle must also pass Python.
    """
    choose = random.Random(seed)
    world.hold(a=choose.randint(-3, 3), b=choose.randint(-3, 3))
    world.start()
    await world.publish()
    fresh = True
    steps = ["kernel"] * 6 + ["publish"] * 4 + ["other", "fill", "cancel", "reduce_only", "halt", "conflict"]
    for _ in range(60):
        step = choose.choice(steps)
        side, qty = choose.choice((BUY, SELL)), choose.randint(1, 2)
        if step == "publish":
            await world.publish()
            fresh = True
            continue
        if step == "kernel":
            allowed = world.python_allows(side, qty)
            conflict = world.guard.position_conflict
            code, sent = await world.send(side, qty)
            if code != hr.R_OK:
                tally[code] += 1
                continue
            assert not conflict
            if world.held and fresh:
                assert allowed, f"seed {seed}: the kernel let through what Python refuses"
                tally["held_ok"] += 1
                halted = world.guard.state == StormGuardState.HALT
                assert sent == (0 if halted else 1)
            tally["sent"] += sent
        elif step == "other":
            await world.python_send(B, side, qty)
        elif step in ("fill", "cancel") and world.working:
            key = choose.choice(list(world.working))
            if step == "fill":
                world.fill(key, 1)
            else:
                world.end(key)
        elif step == "reduce_only":
            world.degrade.reduce_only_active = not world.degrade.reduce_only_active
        elif step == "halt":
            if world.guard.state == StormGuardState.HALT:
                with world.guard._state_lock:
                    world.guard._transition(StormGuardState.NORMAL, "test")
                world.guard._emit_pending_transition()
            else:
                world.guard.trigger_halt("test")
        elif step == "conflict":
            world.guard.set_position_conflict("sample", not world.guard.position_conflict)
            continue
        fresh = False


def test_the_kernel_never_lets_through_what_python_refuses_over_random_histories(world):
    tally: Counter = Counter()
    for seed in range(120):
        asyncio.run(_restart(world, seed, tally))
    assert tally["held_ok"] > 20 and tally["sent"] > 50
    assert {hr.R_POSITION_CONFLICT, hr.R_CLOSE_LIMIT, hr.R_REDUCE_ONLY, hr.R_STORM_HALT} <= set(tally)


async def _restart(world: World, seed: int, tally: Counter) -> None:
    for key in list(world.working):
        world.end(key)
    world.degrade.reduce_only_active = False
    world.guard.set_position_conflict("sample", False)
    with world.guard._state_lock:
        world.guard._transition(StormGuardState.NORMAL, "restart")
    world.guard._emit_pending_transition()
    await _history(world, seed, tally)
