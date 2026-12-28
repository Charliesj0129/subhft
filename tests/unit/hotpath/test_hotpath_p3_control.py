"""Control, feedback and automatic recovery integration contracts."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from hft_platform.hotpath import risk as R
from hft_platform.hotpath.control import RiskPublisher
from hft_platform.risk.engine import RiskEngine
from tests.unit.hotpath import test_hotpath_risk_parity as base

pytestmark = pytest.mark.timeout(func_only=True)


@pytest.fixture
def risk_rig(tmp_path, monkeypatch):
    base.hermetic_env(monkeypatch)
    rig = base.Rig("prod_tuned", base.config_for("prod_tuned", tmp_path), monkeypatch)
    yield rig
    rig.pub.stop()


def test_shadow_publication_preserves_daily_loss_and_stormguard_state(risk_rig, monkeypatch):
    rig = risk_rig
    rig.pub.stop()
    rig.pub = RiskPublisher(rig.hp, rig.engine, base.SID, shadow=True)
    case = base.Case(dl=base.DLState(acc0=-12345, unreal=-54321, boundary_kind=1))
    rig.reset_python_state(case)
    halt = Mock(wraps=rig.engine._check_daily_loss_halt)
    monkeypatch.setattr(RiskEngine, "_check_daily_loss_halt", halt)
    R.p5_dl_request(rig.hp.ctl, R.DLF_HALT | R.DLF_SOFT, rig.clock.wall + 100, rig.clock.wall)
    before = rig.snapshot()
    rig.pub.publish()
    assert rig.pub.apply_kernel_requests() is False
    rig.pub.publish()
    assert rig.pub.errors == 0
    assert rig.snapshot() == before
    halt.assert_not_called()
    assert rig.pub._p5_applied == 0
    assert rig.dl.halt_triggered is False
    assert rig.sg.daily_loss_hold is False
    assert int(rig.sg.state) != 3
    assert int(rig.hp.ctl[R.K_SG_STATE]) == int(rig.sg.state)
    assert int(rig.hp.ctl[R.K_PUBLISH_MONO]) == rig.clock.mono


def test_enforce_publication_adopts_kernel_daily_loss_request(risk_rig, monkeypatch):
    rig = risk_rig
    halt = Mock()
    monkeypatch.setattr(RiskEngine, "_check_daily_loss_halt", halt)
    R.p5_dl_request(rig.hp.ctl, R.DLF_HALT | R.DLF_SOFT, rig.clock.wall + 100, rig.clock.wall)
    rig.pub.publish()
    assert rig.pub.errors == 0
    assert rig.dl.halt_triggered
    assert rig.dl.soft_limit_active
    halt.assert_called_once()


def test_halt_keeps_trading_disarmed_until_explicit_rearm_after_recovery(risk_rig):
    from hft_platform.contracts.strategy import StormGuardState
    from hft_platform.hotpath.control import arm_trading

    rig = risk_rig
    assert int(rig.hp.ctl[R.K_TRADING_ENABLED]) == 1
    rig.sg.trigger_halt("test_halt")
    assert int(rig.hp.ctl[R.K_SG_STATE]) == R.SG_HALT
    assert int(rig.hp.ctl[R.K_TRADING_ENABLED]) == 0
    with rig.sg._state_lock:
        rig.sg._transition(StormGuardState.NORMAL, "test_recovery")
    rig.sg._emit_pending_transition()
    rig.pub.publish()
    assert rig.pub.errors == 0
    assert int(rig.hp.ctl[R.K_SG_STATE]) == R.SG_NORMAL
    assert int(rig.hp.ctl[R.K_TRADING_ENABLED]) == 0
    assert not arm_trading(rig.hp.ctl, reconciled=False, ledger_enforce=True, fresh_publish=True)
    assert int(rig.hp.ctl[R.K_TRADING_ENABLED]) == 0
    assert arm_trading(rig.hp.ctl, reconciled=True, ledger_enforce=True, fresh_publish=True)
    assert int(rig.hp.ctl[R.K_TRADING_ENABLED]) == 1


@pytest.fixture
def pipeline(monkeypatch):
    from types import SimpleNamespace

    from hft_platform.hotpath.assembly import HotpathAssembly, HotpathConfig, HotpathStack
    from hft_platform.hotpath.feedback import OrderedIngress
    from hft_platform.hotpath.lockstep import LockstepComparator
    from tests.unit.hotpath._r47_lockstep import LockstepRig, ManualClock, clear_engine_env, install_clock

    clear_engine_env(monkeypatch)
    clock = ManualClock()
    install_clock(monkeypatch, clock)
    rig = LockstepRig(clock)
    eng = rig.eng
    eng.enable_decisions()
    assembly = HotpathAssembly(
        HotpathConfig(mode="shadow", lockstep_rearm_n=2),
        strategy=rig.strat,
        r47_params=rig.params,
        family_resolver=SimpleNamespace(),
        price_scale=lambda _s: 10000,
    )
    store = SimpleNamespace(net_qty_for_symbol=lambda _s, _sid: rig.strat._local_pos.get(_s, 0))
    publisher = SimpleNamespace(publish=lambda: None, stop=lambda: None)
    comparator = LockstepComparator(assembly._mismatch, 2)
    assembly.bind_runtime(None, store)
    assembly.stack = HotpathStack(
        ("TMFL6",),
        eng,
        None,
        None,
        None,
        None,
        publisher,
        OrderedIngress(eng),
        comparator,
    )
    rig.runner.hotpath_assembly = assembly
    rig.assembly = assembly
    yield rig
    eng.stop()
    rig.close()


def _market(rig, index):
    from tests.unit.hotpath._r47_lockstep import make_bidask

    rig.advance(10_000_000)
    payload = make_bidask(rig.clock.wall, [(20000 + index % 2, 5 + index % 3)], [(20010 + index % 2, 7)])
    event = rig.norm.normalize_bidask(payload)
    rig._run(rig._python_market(event, False))
    rig.eng.drain()
    rig.assembly.stack.comparator.consume(rig.eng.take_decisions())


def test_replay_stream_matches_python_strategy_through_assembly_ingress(pipeline, monkeypatch):
    from unittest.mock import AsyncMock

    from hft_platform.execution.auto_recovery import AutoRecoveryCoordinator
    from hft_platform.execution.positions import PositionStore
    from hft_platform.risk.storm_guard import StormGuard
    from tests.unit.test_auto_recovery import CFG, FakeBroker, Trade

    rig = pipeline
    broker = FakeBroker([Trade("untouched")])
    coordinator = AutoRecoveryCoordinator(
        broker,
        PositionStore(),
        StormGuard(),
        order_mode="sim",
        account_id="ACC",
        config=CFG,
    )
    coordinator._hotpath = rig.assembly
    coordinator.armed = True
    rig.assembly.bind_recovery(coordinator)
    disarm = Mock(wraps=rig.assembly.disarm)
    cancel_all = AsyncMock(wraps=coordinator._cancel_all)
    monkeypatch.setattr(rig.assembly, "disarm", disarm)
    monkeypatch.setattr(coordinator, "_cancel_all", cancel_all)
    for index in range(80):
        _market(rig, index)
        assert rig.state_diff() == {}
    comparator = rig.assembly.stack.comparator
    assert comparator.matches == 80
    assert comparator.mismatches == 0
    assert comparator.ready
    disarm.assert_not_called()
    cancel_all.assert_not_awaited()
    assert broker.cancelled == []
    assert [trade.order.id for trade in broker.open] == ["untouched"]
    assert coordinator.armed
    assert coordinator._escalation_task is None


def test_recovery_snapshot_restores_warm_pe_mfg_and_global_state(pipeline):
    from hft_platform.hotpath import r47 as K
    from hft_platform.hotpath.snapshot import seed_strategy
    from tests.unit.hotpath._r47_lockstep import make_tick

    rig = pipeline
    for index in range(30):
        _market(rig, index)
        rig.advance(1_000_000)
        tick = rig.norm.normalize_tick(make_tick(rig.clock.wall, 20010, 3))
        rig._run(rig._python_market(tick, True))
        rig.eng.drain()
    for value in rig.eng.state.values():
        if value is not rig.eng.state["pe_tab"]:
            value.fill(0)
    seed_strategy(rig.eng, rig.strat, rig.assembly.position_store, rig.assembly.stack.ingress)
    assert rig.state_diff() == {}
    assert rig.eng.state["st"][0, K.ST_PE_QLEN] == 30
    assert rig.eng.state["st"][0, K.ST_MFG_COUNT] > 0
    for index in range(30, 60):
        _market(rig, index)
        assert rig.state_diff() == {}
    assert rig.assembly.stack.comparator.mismatches == 0


def test_feedback_record_roundtrip_preserves_kind_order_and_market_boundary(pipeline):
    from hft_platform.hotpath import layout as L
    from hft_platform.hotpath import r47 as K
    from hft_platform.hotpath.ring import TAIL
    from tests.unit.hotpath._r47_lockstep import make_bidask

    rig = pipeline
    ingress = rig.assembly.stack.ingress
    event = rig.norm.normalize_bidask(make_bidask(rig.clock.wall, [(20000, 4)], [(20010, 6)]))
    assert ingress.market(event)
    messages = (
        (L.FBK_R47_PENDING, {"v0": 3, "v1": 2}),
        (L.FBK_TRACKED, {"v0": 1, "v1": 1}),
        (L.FBK_FILL, {"side": 0, "qty": 1}),
        (L.FBK_TERMINAL, {"side": 1, "remaining": 1}),
        (L.FBK_RISK_FEEDBACK, {"side": 0}),
        (L.FBK_NET_POS, {"v0": 1}),
        (L.FBK_R47_QUOTES, {"v0": 200000000, "v1": 200100000}),
        (L.FBK_R47_CLOCK, {"v0": rig.clock.wall}),
        (L.FBK_CTX_POS, {"v0": -2}),
    )
    for kind, values in messages:
        assert ingress.feedback(kind, "TMFL6", **values)
    slots = rig.eng.feedback.slots
    tail = int(rig.eng.feedback.cursors[TAIL])
    records = slots[tail : rig.eng.feedback.head()].copy()
    columns = {
        "side": L.FB_SIDE,
        "qty": L.FB_QTY,
        "remaining": L.FB_REMAINING,
        "flags": L.FB_FLAGS,
        "v0": L.FB_V0,
        "v1": L.FB_V1,
    }
    for row, (kind, values) in zip(records[-len(messages) :], messages, strict=True):
        expected = [0] * L.FB_WIDTH
        expected[L.FB_KIND] = kind
        expected[L.FB_AFTER_EVENT] = 1
        for key, value in values.items():
            expected[columns[key]] = value
        assert row.tolist() == expected
    rig.eng.drain()
    st = rig.eng.state["st"][0]
    assert (st[K.ST_POS], st[K.ST_PEND_B], st[K.ST_PEND_S]) == (1, 1, 1)
    assert (st[K.ST_TRK_B], st[K.ST_TRK_S]) == (1, 1)
    assert int(rig.eng.rk[0, R.RK_NET]) == 1
    assert (int(st[K.ST_LAST_BID]), int(st[K.ST_LAST_ASK])) == (200000000, 200100000)
    assert int(st[K.ST_LAST_Q_NS]) == rig.clock.wall
    assert int(st[K.ST_CTX_POS]) == -2
    assert rig.eng.feedback.depth() == 0


@pytest.mark.parametrize("loop_driven", [True, False])
@pytest.mark.parametrize("status", [3, 4, 5])
def test_router_feedback_settles_r47_and_ledger_once_on_duplicate_fill(
    pipeline, tmp_path, monkeypatch, status, loop_driven
):
    import asyncio
    from types import SimpleNamespace

    from hft_platform.contracts.execution import FillEvent, OrderEvent, OrderStatus
    from hft_platform.contracts.strategy import IntentType, OrderCommand, OrderIntent, Side, StormGuardState
    from hft_platform.execution.positions import PositionStore
    from hft_platform.execution.router import ExecutionRouter
    from hft_platform.hotpath import layout as L
    from hft_platform.hotpath import r47 as K
    from hft_platform.risk.admission import SharedAdmission

    rig = pipeline
    rig.assembly.loop_driven = loop_driven
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "fills.jsonl"))
    store = PositionStore()
    records = []
    shared = SharedAdmission(
        account_provider=lambda: "test-account",
        position_provider=lambda symbol, strategy: store.net_qty_for_symbol(symbol, strategy),
        limit_provider=lambda _strategy: 2,
        reduce_only_provider=lambda _strategy: False,
        journal=records.append,
    )
    intent = OrderIntent(1, rig.strat.strategy_id, "TMFL6", IntentType.NEW, Side.BUY, 200000000, 1)
    command = OrderCommand(1, intent, 0, StormGuardState.NORMAL)
    assert shared.admit(command)[0]
    shared.mark_sent(1)
    published = []
    queue = asyncio.Queue()
    router = ExecutionRouter(
        SimpleNamespace(publish_nowait=published.append, publish_many_nowait=published.extend),
        queue,
        {},
        store,
        lambda _sid, _oid: None,
        risk_engine=SimpleNamespace(admission=shared),
    )
    router.hotpath_assembly = rig.assembly
    rig.assembly.position_store = store
    rig.strat._pending_buy["TMFL6"] = 1
    assert rig.assembly._feedback(L.FBK_R47_PENDING, "TMFL6", v0=1)
    order = OrderEvent(
        order_id="order-1",
        strategy_id=rig.strat.strategy_id,
        symbol="TMFL6",
        status=OrderStatus.SUBMITTED,
        submitted_qty=1,
        filled_qty=0,
        remaining_qty=1,
        price=200000000,
        side=Side.BUY,
        ingest_ts_ns=rig.clock.wall,
        broker_ts_ns=rig.clock.wall,
        client_order_id=f"{rig.strat.strategy_id}:1",
    )
    fill = FillEvent(
        fill_id="deal-1",
        account_id="test-account",
        order_id="order-1",
        strategy_id=rig.strat.strategy_id,
        symbol="TMFL6",
        side=Side.BUY,
        qty=1,
        price=200000000,
        fee=0,
        tax=0,
        ingest_ts_ns=rig.clock.wall,
        match_ts_ns=rig.clock.wall,
        client_order_id=order.client_order_id,
    )
    terminal = OrderEvent(
        order_id="order-1",
        strategy_id=rig.strat.strategy_id,
        symbol="TMFL6",
        status=OrderStatus(status),
        submitted_qty=1,
        filled_qty=1,
        remaining_qty=0,
        price=200000000,
        side=Side.BUY,
        ingest_ts_ns=rig.clock.wall,
        broker_ts_ns=rig.clock.wall,
        client_order_id=order.client_order_id,
    )
    router.normalizer.normalize_order = lambda raw: raw.data
    router.normalizer.normalize_fill = lambda raw: raw.data
    router.normalizer.terminal_filled_qty = lambda _raw, _qty: 1

    async def run():
        task = asyncio.create_task(router.run())
        try:
            for topic, event in (("order", order), ("order", terminal), ("deal", fill), ("deal", fill)):
                queue.put_nowait(SimpleNamespace(topic=topic, data=event, ingest_ts_ns=rig.clock.wall))
            await queue.join()
            for event in published:
                await rig.runner.process_event(event)
        finally:
            await router.stop()
            task.cancel()
            await task

    rig._run(run())
    rig.eng.drain()
    assert store.net_qty_for_symbol("TMFL6", rig.strat.strategy_id) == 1
    assert rig.strat._local_pos["TMFL6"] == 1
    assert rig.eng.state["st"][0, K.ST_POS] == 1
    assert rig.eng.state["st"][0, K.ST_PEND_B] == 0
    assert rig.eng.state["st"][0, K.ST_TRK_B] == 0
    assert shared.pending_quantities("TMFL6", rig.strat.strategy_id) == (0, 0)
    assert len(shared) == 0
    assert [row["op"] for row in records].count("settle_external") == 1
    assert [row["op"] for row in records].count("terminal") == 1
    assert rig.assembly._fills_applied == ({} if loop_driven else {"order-1": 1})


def test_mismatch_recovery_awaits_cancel_then_reseeds_and_rearms(pipeline, monkeypatch):
    import asyncio
    import inspect
    import time
    from types import SimpleNamespace

    from hft_platform.execution.auto_recovery import AutoRecoveryCoordinator
    from hft_platform.execution.positions import PositionStore
    from hft_platform.hotpath import snapshot
    from hft_platform.risk.storm_guard import StormGuard
    from tests.unit.test_auto_recovery import CFG, FakeBroker, FakeTime, Trade

    rig = pipeline
    assembly = rig.assembly
    steps = []
    started = asyncio.Event()
    cancelled = asyncio.Event()
    allow_cancel = asyncio.Event()
    broker = FakeBroker([Trade("working-1"), Trade("working-2")])
    fake = FakeTime()
    store = PositionStore()
    guard = StormGuard()
    original_seed = snapshot.seed_strategy
    assembly.config = type(assembly.config)(mode="enforce", lockstep_rearm_n=2)
    assembly.mode = "enforce"
    assembly.stack.publisher = SimpleNamespace(
        publish=lambda: rig.eng.ctl.__setitem__(R.K_PUBLISH_MONO, time.monotonic_ns()),
        stop=lambda: None,
    )
    rig.eng.ctl[R.K_PUBLISH_MAX_AGE] = 10**12
    rig.eng.ctl[R.K_TRADING_ENABLED] = 1
    assembly.bind_runtime(None, store)

    def seed(*args):
        assert cancelled.is_set()
        steps.append("reseed")
        original_seed(*args)

    async def blocking(fn, *args):
        if getattr(fn, "__name__", "") == "cancel_order":
            steps.append("cancel-start")
            started.set()
            await allow_cancel.wait()
            result = fn(*args)
            cancelled.set()
            steps.append("cancel-finished")
            return result
        result = fn(*args)
        return await result if inspect.isawaitable(result) else result

    async def sleep(seconds):
        await fake.sleep(seconds)
        if assembly._seeded_generation == assembly.arm_generation:
            for index in range(2):
                assembly.stack.comparator.expected(900 + index, 0, ())
                assembly.stack.comparator.consume([[900 + index, 0, 0, 0, 0, 0]])
        await asyncio.sleep(0)

    monkeypatch.setattr(snapshot, "seed_strategy", seed)
    coordinator = AutoRecoveryCoordinator(
        broker,
        store,
        guard,
        order_mode="sim",
        account_id="ACC",
        config=CFG,
        run_blocking=blocking,
        sleep=sleep,
        clock_ns=fake.clock,
        strategies=lambda: [rig.strat],
        on_armed=lambda: steps.append("rearm"),
    )
    coordinator._hotpath = assembly
    coordinator.armed = True
    assembly.bind_recovery(coordinator)
    original_disarm = assembly.disarm
    original_cancel_all = coordinator._cancel_all
    cancellation_batches = []

    def disarm():
        original_disarm()
        assert int(rig.eng.ctl[R.K_TRADING_ENABLED]) == 0
        steps.append("disarm")

    async def cancel_all(working):
        assert int(rig.eng.ctl[R.K_TRADING_ENABLED]) == 0
        cancellation_batches.append(len(working))
        if working:
            steps.append("cancel-all")
        return await original_cancel_all(working)

    monkeypatch.setattr(assembly, "disarm", disarm)
    monkeypatch.setattr(coordinator, "_cancel_all", cancel_all)

    async def run():
        assembly._loop = asyncio.get_running_loop()
        assembly.stack.comparator.expected(1, 0, ())
        assembly.stack.comparator.consume([[1, 0, 1, 0, 1, 1], [1, 0, 0, 0, 0, 0]])
        assert int(rig.eng.ctl[R.K_TRADING_ENABLED]) == 0
        await started.wait()
        assert "reseed" not in steps
        assert steps == ["disarm", "disarm", "cancel-all", "cancel-start"]
        assert not coordinator.armed
        allow_cancel.set()
        result = await coordinator._escalation_task
        assert result.armed
        assert int(rig.eng.ctl[R.K_TRADING_ENABLED]) == 1
        assert steps == [
            "disarm",
            "disarm",
            "cancel-all",
            "cancel-start",
            "cancel-finished",
            "cancel-start",
            "cancel-finished",
            "reseed",
            "rearm",
        ]
        assert sum(cancellation_batches) == 2
        assert broker.cancelled == ["working-1", "working-2"]
        assert broker.open == []
        assert assembly.stack.comparator.mismatches == 1
        assert not assembly._mismatch_pending

    rig._run(run())


def test_teardown_closes_producers_before_kernel_and_journal(pipeline, monkeypatch):
    from types import SimpleNamespace

    rig = pipeline
    assembly = rig.assembly
    stack = assembly.stack
    steps = []
    original_close = stack.ingress.close
    original_stop = rig.eng.stop
    original_disarm = assembly.disarm

    def disarm():
        original_disarm()
        assert int(rig.eng.ctl[R.K_TRADING_ENABLED]) == 0
        steps.append("disarm")

    def close():
        steps.append("ingress-close")
        original_close()

    def kernel_stop():
        assert stack.ingress.closed
        steps.append("kernel-stop")
        original_stop()

    monkeypatch.setattr(stack.ingress, "close", close)
    monkeypatch.setattr(assembly, "disarm", disarm)
    monkeypatch.setattr(rig.eng, "stop", kernel_stop)
    stack.publisher = SimpleNamespace(stop=lambda: steps.append("publisher-stop"))
    stack.consumer = SimpleNamespace(
        stop=lambda: steps.append("consumer-stop"),
        stop_producing=lambda: steps.append("consumer-stop"),
        abort_remaining=lambda: steps.append("command-abort"),
    )
    assembly.journal = SimpleNamespace(close=lambda _timeout: steps.append("journal-close") or True)
    rig.eng.ctl[R.K_TRADING_ENABLED] = 1
    assembly.stop()
    assert steps == [
        "disarm",
        "ingress-close",
        "publisher-stop",
        "consumer-stop",
        "kernel-stop",
        "command-abort",
        "journal-close",
    ]
    assert not stack.ingress.feedback(1, "TMFL6", qty=1)
    assert assembly.stack is None
    assert assembly.journal is None


@pytest.mark.parametrize(
    ("relative_path", "expected_sha256"),
    [
        ("config/live/strategies.yaml", "1374c01e17d7742e084b74dfa7fc250e33ba24e4da41022d55d19436b7330f4f"),
        ("config/loops/r47_tmf_v1.yaml", "2a71e37bf48a2f13a73351d1be2535d1980b03287b86bc24e9a30cf8a9328e68"),
    ],
)
def test_frozen_r47_registry_content_matches_pinned_digest(relative_path, expected_sha256):
    import hashlib
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    assert hashlib.sha256((root / relative_path).read_bytes()).hexdigest() == expected_sha256


def test_dispatch_refuses_queued_new_after_disarm_and_generation_change(pipeline):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from hft_platform.contracts.strategy import IntentType, OrderCommand, OrderIntent, Side, StormGuardState

    rig = pipeline
    assembly = rig.assembly
    adapter = SimpleNamespace(execute_with_outcome=AsyncMock())
    admission = SimpleNamespace(admit=Mock(return_value=(True, "OK")))
    assembly.bind_runtime(SimpleNamespace(admission=admission), assembly.position_store, adapter)
    intent = OrderIntent(1, rig.strat.strategy_id, "TMFL6", IntentType.NEW, Side.BUY, 200000000, 1)
    command = OrderCommand(1, intent, 0, StormGuardState.NORMAL)
    generation = assembly.arm_generation
    assembly.disarm()
    rig.eng.ctl[R.K_TRADING_ENABLED] = 1
    rig._run(assembly._dispatch_on_loop(command, generation))
    adapter.execute_with_outcome.assert_not_awaited()
    admission.admit.assert_not_called()
    assert rig.eng.feedback.depth() >= 1


@pytest.mark.parametrize("state", [-1, 4, 99])
def test_unknown_stormguard_state_rejects_new_while_cancels_pass(pipeline, state):
    import numpy as np

    from hft_platform.hotpath import layout as L
    from hft_platform.order.command_consumer import halt_raised

    rig = pipeline
    row = np.zeros(L.CMD_WIDTH, dtype=np.int64)
    row[L.CMD_KIND] = L.OP_NEW
    rig.eng.ctl[R.K_SG_STATE] = state
    assert halt_raised(rig.eng.ctl, row)
    assert R.check_storm_guard(rig.eng.ctl, 1, 0) == R.R_STORM_HALT
    row[L.CMD_KIND] = L.OP_CANCEL_SIDE
    consumer = rig.assembly._consumer_factory(
        rig.eng,
        builder=lambda _fields: None,
        dispatch=lambda _cmd: None,
        on_abort=Mock(),
        on_other=Mock(),
    )
    from hft_platform.hotpath.kernel import write_cmd

    assert write_cmd(
        rig.eng.cmds.slots,
        rig.eng.cmds.cursors,
        rig.eng.cmds.mask,
        rig.eng.state["g"],
        L.OP_CANCEL_SIDE,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        state,
        0,
        0,
        0,
        0,
        0,
    )
    assert consumer.step() == 0
    assert consumer.other == 1
    assert consumer.dispatched == 0


def test_packer_stack_routes_market_through_ingress_without_engine_publish(pipeline, monkeypatch):
    """With a QuotePacker present the assembly keeps the ingress book update but never publishes a market row."""
    import asyncio

    from tests.unit.hotpath._r47_lockstep import make_bidask

    rig = pipeline
    assembly = rig.assembly
    stack = assembly.stack
    event = rig.norm.normalize_bidask(make_bidask(rig.clock.wall, [(20000, 4)], [(20010, 6)]))
    market = Mock(wraps=stack.ingress.market)
    monkeypatch.setattr(stack.ingress, "market", market)

    def dispatch():
        async def call():
            return assembly.before_event(event)

        return asyncio.run(call())

    stack.packer = object()
    dispatch()
    assert market.call_args.kwargs == {"publish": False}
    assert rig.eng.events.depth() == 0
    stack.packer = None
    dispatch()
    assert market.call_args.kwargs == {"publish": True}
    assert rig.eng.events.depth() == 1


def _order_event(rig, side, status):
    from hft_platform.contracts.execution import OrderEvent

    return OrderEvent(
        order_id=f"order-{int(side)}",
        strategy_id=rig.strat.strategy_id,
        symbol="TMFL6",
        status=status,
        submitted_qty=1,
        filled_qty=0,
        remaining_qty=1,
        price=200000000,
        side=side,
        ingest_ts_ns=rig.clock.wall,
        broker_ts_ns=rig.clock.wall,
        client_order_id=f"{rig.strat.strategy_id}:{int(side)}",
    )


def _quote_then_cancel_both_sides(rig, status_block):
    """Quote both sides, then deliver both CANCELLED statuses the way ExecutionRouter.run does."""
    import asyncio
    from types import SimpleNamespace

    from hft_platform.contracts.execution import OrderStatus
    from hft_platform.contracts.strategy import Side
    from hft_platform.execution.normalizer import RawExecEvent
    from hft_platform.execution.router import ExecutionRouter

    router = ExecutionRouter(
        SimpleNamespace(publish_nowait=lambda _e: None, publish_many_nowait=lambda _e: None),
        asyncio.Queue(),
        {},
        rig.assembly.position_store,
        lambda _sid, _oid: None,
    )
    router.hotpath_assembly = rig.assembly
    _market(rig, 0)
    assert (rig.pstate()["pend_b"], rig.pstate()["pend_s"]) == (1, 1)
    assert rig.state_diff() == {}
    for side in (Side.BUY, Side.SELL):
        rig._run(rig.runner.process_event(_order_event(rig, side, OrderStatus.SUBMITTED)))
    for side in (Side.BUY, Side.SELL):
        cancelled = _order_event(rig, side, OrderStatus.CANCELLED)
        router._admission_order_terminal(cancelled, RawExecEvent("order", {"status": status_block}, rig.clock.wall))
        rig._run(rig.runner.process_event(cancelled))
    rig.eng.drain()


UNUSABLE_CANCEL_QUANTITIES = (
    {"order_quantity": 0, "cancel_quantity": 1},
    {"order_quantity": 1, "cancel_quantity": 0},
    {},
)


@pytest.mark.parametrize("status_block", ({"order_quantity": 1, "cancel_quantity": 1}, *UNUSABLE_CANCEL_QUANTITIES))
def test_shadow_mirrors_python_pending_release_on_every_cancel(pipeline, status_block):
    rig = pipeline
    _quote_then_cancel_both_sides(rig, status_block)
    assert rig.state_diff() == {}
    quotes = rig.strat._quotes_sent
    rig.advance(2_000_000_000)
    _market(rig, 1)
    assert rig.strat._quotes_sent > quotes
    assert rig.assembly.stack.comparator.mismatches == 0
    assert rig.state_diff() == {}


@pytest.mark.parametrize("status_block", UNUSABLE_CANCEL_QUANTITIES)
def test_enforce_keeps_pending_when_a_cancel_reports_no_usable_quantity(pipeline, status_block):
    rig = pipeline
    _market(rig, 0)
    rig.assembly.mode = "enforce"
    rig.assembly.on_terminal_unconfirmed(
        _order_event(rig, 0, 4),
        order_quantity=status_block.get("order_quantity"),
        cancel_quantity=status_block.get("cancel_quantity"),
    )
    rig.eng.drain()
    assert rig.kstate()["pend_b"] == 1
    assert rig.assembly.terminals_unconfirmed == 1


def test_lockstep_mismatch_log_carries_both_decisions():
    from structlog.testing import capture_logs

    from hft_platform.hotpath import r47 as K
    from hft_platform.hotpath.lockstep import LockstepComparator

    reasons = []
    comparator = LockstepComparator(reasons.append, 2)
    comparator.expected(7, 0, ((K.IBK_NEW, 0, 386540000, 1),))
    with capture_logs() as logs:
        comparator.consume([[7, 0, K.IBK_CANCEL, 1, 0, 0], [7, 0, 0, 0, 0, 0]])
    assert reasons == ["decision_mismatch:7:0"]
    (entry,) = [row for row in logs if row["event"] == "hotpath_lockstep_mismatch"]
    assert entry["python"] == [(K.IBK_NEW, 0, 386540000, 1)]
    assert entry["kernel"] == [(K.IBK_CANCEL, 1, 0, 0)]


@pytest.mark.parametrize(
    ("data", "expected"),
    (
        ({"status": {"order_quantity": 0, "cancel_quantity": 1}}, (0, 1)),
        ({"status": {"order_quantity": "2"}}, (2, None)),
        ({"order_quantity": 3, "cancel_quantity": 3}, (3, 3)),
        ("Cancelled", (None, None)),
    ),
)
def test_cancel_quantities_reports_what_the_status_carries(data, expected):
    from hft_platform.execution.normalizer import ExecutionNormalizer, RawExecEvent

    assert ExecutionNormalizer().cancel_quantities(RawExecEvent("order", data, 1)) == expected


def test_teardown_disarms_under_the_arming_lock_and_supersedes_a_pending_arm(pipeline, monkeypatch):
    """An arm that read the old stack's generation is refused once the stack is torn down."""
    import threading

    from hft_platform.hotpath import assembly as assembly_module

    assembly = pipeline.assembly
    generation = assembly.arm_generation
    held: list[bool] = []
    original = assembly_module._disarm

    def disarm(engine):
        outcome: list[bool] = []

        def probe() -> None:
            got = assembly.arming_lock.acquire(blocking=False)
            if got:
                assembly.arming_lock.release()
            outcome.append(got)

        thread = threading.Thread(target=probe)
        thread.start()
        thread.join()
        held.append(not outcome[0])
        original(engine)

    monkeypatch.setattr(assembly_module, "_disarm", disarm)
    assembly._teardown_stack()
    assert held == [True]
    assert assembly.arm_generation != generation
