"""Hot-path assembly: configuration refusals, enforce dispatch, lockstep bookkeeping, recovery and ordered stop."""

from __future__ import annotations

import asyncio
import os
import struct
import threading
import time
from collections import deque
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import numpy as np
import pytest

from hft_platform.contracts.execution import FillEvent, OrderEvent, OrderStatus
from hft_platform.contracts.family_resolver import ContractFamilyResolver
from hft_platform.contracts.strategy import IntentType, RiskFeedback, Side, StormGuardState
from hft_platform.events import BidAskEvent, GapEvent, LOBStatsEvent
from hft_platform.hotpath import assembly as asm
from hft_platform.hotpath import layout as L
from hft_platform.hotpath import r47, risk
from hft_platform.hotpath.assembly import (
    MODE_ENFORCE,
    MODE_SHADOW,
    HotpathAssembly,
    HotpathBootRefused,
    HotpathConfig,
    HotpathConfigError,
    HotpathShutdownError,
    HotpathStack,
    load_hotpath_config,
)
from hft_platform.hotpath.engine import UnsupportedConfigError
from hft_platform.hotpath.journal import HEADER_WORDS, REC_BYTES, RING_MAGIC, VERSION
from hft_platform.hotpath.ring import CURSOR_WORDS, HEAD, TAIL
from hft_platform.order.command_consumer import DispatchNotSent

pytestmark = pytest.mark.timeout(func_only=True)

SYMBOL = "TMFL6"
OTHER = "TMFL7"
STRATEGY_ID = asm.R47_STRATEGY_ID


@pytest.fixture(autouse=True)
def warm(compiled_kernels):
    return None


class FakeRing:
    def __init__(self, capacity=64, queued=0):
        self.capacity = capacity
        self.queued = queued
        self.cursors = np.zeros(CURSOR_WORDS, dtype=np.int64)
        self.cursors[HEAD] = 9
        self.cursors[TAIL] = 4

    def depth(self):
        return self.queued


class FakeEngine:
    def __init__(self, symbols, log):
        self.symbol_ids = {symbol: index for index, symbol in enumerate(symbols)}
        self.ctl, _ = risk.new_control(len(symbols))
        self.events = FakeRing()
        self.feedback = FakeRing()
        self.decisions = FakeRing()
        self.state = {"g": np.zeros(8, dtype=np.int64)}
        self.log = log
        self.fail = set()
        self.rows = [[7, 0, 1, 0, 100, 1]]

    def stop(self):
        self.log.append("engine.stop")
        if "stop" in self.fail:
            raise RuntimeError("kernel stuck")

    def start(self, cpu=None):
        self.log.append(("engine.start", cpu))

    def drain(self, events, feedback):
        self.log.append(("engine.drain", events, feedback))
        if "drain" in self.fail:
            raise RuntimeError("drain broke")

    def take_decisions(self):
        return self.rows

    def reanchor_clock(self):
        self.log.append("engine.reanchor")
        if "reanchor" in self.fail:
            raise RuntimeError("clock broke")


class FakeConsumer:
    def __init__(self, log):
        self.log = log
        self.fail = set()

    def start(self):
        self.log.append("consumer.start")

    def stop(self, abort_pending=True):
        self.log.append(("consumer.stop", abort_pending))
        if "stop" in self.fail:
            raise RuntimeError("consumer stuck")

    def abort_remaining(self):
        self.log.append("consumer.abort_remaining")
        if "abort" in self.fail:
            raise RuntimeError("abort broke")


class FakePublisher:
    def __init__(self, log):
        self.log = log
        self.fail = set()

    def publish(self):
        self.log.append("publisher.publish")

    def stop(self):
        self.log.append("publisher.stop")
        if "stop" in self.fail:
            raise RuntimeError("publisher stuck")


class FakeIngress:
    def __init__(self):
        self.calls = []
        self.markets = []
        self.accept = True
        self.market_ok = True
        self.closed = False

    def feedback(self, kind, symbol, **values):
        self.calls.append((kind, symbol, values))
        return self.accept

    def market(self, event, *, publish=True):
        self.markets.append((event, publish))
        return self.market_ok

    def close(self):
        self.closed = True


class FakeComparator:
    def __init__(self):
        self.ready = False
        self.expected_calls = []
        self.consumed = []
        self.resets = 0

    def expected(self, sequence, symbol, decisions):
        self.expected_calls.append((sequence, symbol, decisions))

    def consume(self, rows):
        self.consumed.append(rows)

    def reset(self):
        self.resets += 1


class FakeStrategy:
    strategy_id = STRATEGY_ID
    contract_families = ()

    def __init__(self):
        self._local_pos = {}
        self._pending_buy = {}
        self._pending_sell = {}
        self._last_bid = {}
        self._last_ask = {}
        self._last_quote_ns = {}
        self._inflight_buy_oids = {}
        self._inflight_sell_oids = {}
        self._active_buy_oid = {}
        self._active_sell_oid = {}
        self._ttl_released_keys = set()
        self.feedbacks = []

    def on_risk_feedback(self, feedback):
        self.feedbacks.append(feedback)


class FakePositions:
    def __init__(self):
        self.net = {}

    def net_qty_for_symbol(self, symbol, strategy_id):
        return self.net.get(symbol, 0)


class FakeLoop:
    def __init__(self, closed=False, refuse=False):
        self.calls = []
        self.closed = closed
        self.refuse = refuse
        self.tasks = []

    def call_soon_threadsafe(self, fn, *args):
        if self.refuse:
            raise RuntimeError("Event loop is closed")
        self.calls.append((fn, args))

    def is_closed(self):
        return self.closed

    def create_task(self, coroutine):
        coroutine.close()
        self.tasks.append(coroutine)
        return SimpleNamespace(done=lambda: False)


def make(
    mode=MODE_ENFORCE,
    drive="inline",
    symbols=(SYMBOL,),
    stack=True,
    publisher=True,
    ingress=True,
    packer=True,
    **config,
):
    assembly = HotpathAssembly(
        HotpathConfig(mode=mode, drive=drive, **config),
        strategy=FakeStrategy(),
        r47_params={},
        family_resolver=ContractFamilyResolver(),
        price_scale=lambda _symbol: 10_000,
    )
    assembly.log = []
    assembly.position_store = FakePositions()
    if stack:
        engine = FakeEngine(symbols, assembly.log)
        assembly.stack = HotpathStack(
            tuple(symbols),
            engine,
            FakeConsumer(assembly.log),
            SimpleNamespace(),
            asm.CountingSink(),
            asm.CountingSink(),
            FakePublisher(assembly.log) if publisher else None,
            FakeIngress() if ingress else None,
            FakeComparator() if ingress else None,
            SimpleNamespace(symbol_ids=engine.symbol_ids) if packer else None,
        )
    return assembly


def feedback_kinds(assembly):
    return [call[0] for call in assembly.stack.ingress.calls]


def released(assembly):
    return [(f.symbol, int(f.side), f.reason_code) for f in assembly.strategy.feedbacks]


def test_a_config_with_an_unknown_drive_blank_path_or_non_mapping_file_is_refused(tmp_path):
    with pytest.raises(HotpathConfigError, match="drive must be inline or thread"):
        HotpathConfig(drive="spin")
    path = tmp_path / "hotpath.yaml"
    path.write_text("journal_ring_dir: '  '\n")
    with pytest.raises(HotpathConfigError, match="journal_ring_dir must be a non-empty path"):
        load_hotpath_config(path, env={})
    path.write_text("- mode\n- shadow\n")
    with pytest.raises(HotpathConfigError, match="must hold a mapping"):
        load_hotpath_config(path, env={})
    path.write_text("")
    assert load_hotpath_config(path, env={}).mode == asm.MODE_OFF


@pytest.mark.parametrize("value", ["0", "true", "'5'", "-1"])
def test_the_lockstep_rearm_count_must_be_a_positive_integer(tmp_path, value):
    path = tmp_path / "hotpath.yaml"
    path.write_text(f"lockstep_rearm_n: {value}\n")
    with pytest.raises(HotpathConfigError, match="lockstep_rearm_n must be a positive int"):
        load_hotpath_config(path, env={})


def test_enforce_guards_name_an_unparseable_pending_ledger_mode():
    env = {"HFT_PENDING_LEDGER": "bogus", "HFT_ORDER_MODE": "live"}
    with pytest.raises(HotpathBootRefused, match="HFT_PENDING_LEDGER must be enforce, got [\"']invalid"):
        asm.check_enforce_guards({"loop_id": asm.LIVE_LOOP_ID}, [STRATEGY_ID], env)


def test_the_registry_params_come_from_exactly_one_enabled_r47_entry(monkeypatch):
    entries = []
    monkeypatch.setattr(
        "hft_platform.strategy.registry.StrategyRegistry", lambda path: SimpleNamespace(configs=list(entries))
    )
    with pytest.raises(UnsupportedConfigError, match="expected one enabled R47_MAKER_TMF entry"):
        asm.r47_registry_params("strategies.yaml")
    entries.append(SimpleNamespace(strategy_id=STRATEGY_ID, enabled=False, params={"max_pos": 1}))
    with pytest.raises(UnsupportedConfigError):
        asm.r47_registry_params("strategies.yaml")
    entries.append(SimpleNamespace(strategy_id=STRATEGY_ID, enabled=True, params={"max_pos": 2}))
    assert asm.r47_registry_params("strategies.yaml") == {"max_pos": 2}
    entries.append(SimpleNamespace(strategy_id=STRATEGY_ID, enabled=True, params=None))
    with pytest.raises(UnsupportedConfigError):
        asm.r47_registry_params("strategies.yaml")


def test_a_failing_metric_never_blocks_the_fallback_to_off(monkeypatch):
    warnings = []

    def broken():
        raise RuntimeError("registry down")

    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", broken)
    monkeypatch.setattr(asm.logger, "warning", lambda event, **fields: warnings.append((event, fields["reason"])))
    assert asm.count_fallback("build_failed") is None
    assert warnings == [("hotpath_fallback_metric_failed", "build_failed")]


def test_the_shadow_dispatcher_counts_every_command_and_proves_none_was_sent():
    dispatcher = asm.ShadowDispatcher()
    assert dispatcher.commands == 0
    with pytest.raises(DispatchNotSent):
        dispatcher(object())
    assert dispatcher.commands == 1
    row = np.zeros(L.CMD_WIDTH, dtype=np.int64)
    with pytest.raises(DispatchNotSent):
        dispatcher.dispatch_row(object(), row)
    assert dispatcher.commands == 2
    assert row[L.CMD_SDK_TSC] > 0


def test_the_refusing_dispatcher_reports_every_new_as_provably_not_sent():
    dispatcher = asm.RefusingDispatcher()
    for expected in (1, 2):
        with pytest.raises(DispatchNotSent, match="not wired"):
            dispatcher(object())
        assert dispatcher.refused == expected


def write_ring(directory, name, epoch, capacity=2, stored_epoch=None, **overrides):
    values = {"magic": RING_MAGIC, "version": VERSION, "capacity": capacity, "epoch": stored_epoch or epoch}
    values.update(overrides)
    header = struct.pack("<4q", values["magic"], values["version"], values["capacity"], values["epoch"])
    body = bytes(HEADER_WORDS * 8 + capacity * REC_BYTES - len(header))
    path = directory / f"hft-hotpath-journal-{name}-e{epoch:06d}.ring"
    path.write_bytes(header + body)
    return path


@pytest.mark.parametrize("epoch", [0, -1, True, 2.0, "3"])
def test_journal_cleanup_needs_a_positive_integer_epoch(tmp_path, epoch):
    with pytest.raises(HotpathConfigError, match="journal epoch must be a positive integer"):
        asm.cleanup_stale_journal_rings(str(tmp_path), "r47_tmf_v1", epoch)


def test_journal_cleanup_removes_only_older_valid_rings_owned_by_this_engine(tmp_path):
    old = write_ring(tmp_path, "r47_tmf_v1", 3)
    same = write_ring(tmp_path, "r47_tmf_v1", 10)
    newer = write_ring(tmp_path, "r47_tmf_v1", 12)
    foreign = write_ring(tmp_path, "other", 2)
    wrong_magic = write_ring(tmp_path, "r47_tmf_v1", 2, magic=1)
    wrong_version = write_ring(tmp_path, "r47_tmf_v1", 8, version=VERSION + 1)
    wrong_epoch = write_ring(tmp_path, "r47_tmf_v1", 4, stored_epoch=6)
    odd_capacity = write_ring(tmp_path, "r47_tmf_v1", 1, capacity=3)
    bad_size = write_ring(tmp_path, "r47_tmf_v1", 6)
    bad_size.write_bytes(bad_size.read_bytes() + b"\0")
    short = tmp_path / "hft-hotpath-journal-r47_tmf_v1-e000005.ring"
    short.write_bytes(b"\0" * 8)
    unpadded = tmp_path / "hft-hotpath-journal-r47_tmf_v1-e7.ring"
    unpadded.write_bytes(b"x")
    linked = tmp_path / "hft-hotpath-journal-r47_tmf_v1-e000009.ring"
    linked.symlink_to(same)
    assert asm.cleanup_stale_journal_rings(str(tmp_path), "r47_tmf_v1", 10) == 1
    survivors = {entry.name for entry in tmp_path.iterdir()}
    assert old.name not in survivors
    for kept in (
        same,
        newer,
        foreign,
        wrong_magic,
        wrong_version,
        wrong_epoch,
        odd_capacity,
        bad_size,
        short,
        unpadded,
        linked,
    ):
        assert kept.name in survivors


@pytest.mark.skipif(os.getuid() == 0, reason="root can read a mode 000 file")
def test_journal_cleanup_keeps_a_ring_it_cannot_open(tmp_path):
    ring = write_ring(tmp_path, "r47_tmf_v1", 1)
    ring.chmod(0)
    try:
        assert asm.cleanup_stale_journal_rings(str(tmp_path), "r47_tmf_v1", 5) == 0
    finally:
        ring.chmod(0o600)
    assert ring.exists()


def test_journal_cleanup_keeps_a_ring_that_was_replaced_between_the_check_and_the_unlink(tmp_path, monkeypatch):
    ring = write_ring(tmp_path, "r47_tmf_v1", 1)
    real_stat = os.stat

    def swapped(path, *args, **kwargs):
        result = real_stat(path, *args, **kwargs)
        if kwargs.get("dir_fd") is not None and str(path).endswith(".ring"):
            fields = list(tuple(result)[:10])
            fields[1] += 1
            return os.stat_result(fields)
        return result

    monkeypatch.setattr(os, "stat", swapped)
    assert asm.cleanup_stale_journal_rings(str(tmp_path), "r47_tmf_v1", 5) == 0
    monkeypatch.undo()
    assert ring.exists()


def test_policy_blocks_disarm_and_schedule_one_recovery_only_in_enforce_for_the_r47_strategy():
    assembly = make()
    loop = FakeLoop()
    assembly._loop = loop
    ctl = assembly.stack.engine.ctl
    ctl[risk.K_TRADING_ENABLED] = 1
    assembly.policy_blocked(object())
    assert ctl[risk.K_TRADING_ENABLED] == 1
    assert assembly.arm_generation == 0
    assembly.policy_blocked(assembly.strategy)
    assert ctl[risk.K_TRADING_ENABLED] == 0
    assert assembly.arm_generation == 2
    assembly.policy_blocked(assembly.strategy)
    assert [args for _fn, args in loop.calls] == [("python_strategy_policy_blocked",)]
    shadow = make(MODE_SHADOW)
    shadow.policy_blocked(shadow.strategy)
    assert shadow.arm_generation == 0


def test_arm_state_needs_a_publisher_and_reports_freshness_drain_and_comparator_readiness():
    assert make(stack=False).arm_state() is None
    assert make(publisher=False).arm_state() is None
    assembly = make()
    stack = assembly.stack
    ctl = stack.engine.ctl
    ctl[risk.K_PUBLISH_MONO] = time.monotonic_ns()
    ctl[risk.K_PUBLISH_MAX_AGE] = 10**12
    stack.comparator.ready = True
    returned_ctl, fresh, ready, generation = assembly.arm_state()
    assert returned_ctl is ctl
    assert fresh
    assert ready
    assert generation == 0
    stack.engine.events.queued = 1
    assert not assembly.arm_state()[2]
    stack.engine.events.queued = 0
    stack.engine.feedback.queued = 1
    assert not assembly.arm_state()[2]
    stack.engine.feedback.queued = 0
    assembly._mismatch_pending = True
    assert not assembly.arm_state()[2]
    assembly._mismatch_pending = False
    ctl[risk.K_PUBLISH_MONO] = time.monotonic_ns() - 10**9
    ctl[risk.K_PUBLISH_MAX_AGE] = 1
    assert not assembly.arm_state()[1]


def test_a_mismatch_escalates_to_recovery_in_enforce_and_reseeds_locally_in_shadow(monkeypatch):
    enforce = make()
    escalations = []
    enforce.recovery = SimpleNamespace(escalate=escalations.append)
    enforce._reseed_scheduled = True
    enforce._recover_mismatch("lockstep")
    assert escalations == ["hotpath_lockstep:lockstep"]
    assert not enforce._reseed_scheduled
    enforce._stop.set()
    enforce._recover_mismatch("ignored")
    assert escalations == ["hotpath_lockstep:lockstep"]
    bare = make()
    bare._recover_mismatch("nobody listening")
    shadow = make(MODE_SHADOW)
    scheduled = []
    monkeypatch.setattr(shadow, "_schedule_shadow_reseed", scheduled.append)
    shadow._recover_mismatch("lockstep")
    assert scheduled == ["lockstep"]


@pytest.mark.asyncio
async def test_a_shadow_reseed_runs_at_most_once_per_window_and_never_without_a_loop():
    shadow = make(MODE_SHADOW)
    clock = [100.0]
    shadow._shadow_clock = lambda: clock[0]
    runs = []

    async def prepare():
        runs.append(clock[0])
        return True

    shadow.prepare_recovery = prepare
    shadow._schedule_shadow_reseed("no loop yet")
    assert shadow.shadow_reseeds == 0
    shadow._loop = asyncio.get_running_loop()
    shadow._schedule_shadow_reseed("first")
    shadow._schedule_shadow_reseed("while the first runs")
    assert shadow.shadow_reseeds == 1
    await shadow._shadow_task
    clock[0] = 102.0
    shadow._schedule_shadow_reseed("inside the window")
    assert shadow.shadow_reseeds == 1
    clock[0] = 106.0
    shadow._schedule_shadow_reseed("after the window")
    await shadow._shadow_task
    assert shadow.shadow_reseeds == 2
    assert runs == [100.0, 106.0]
    assert shadow.shadow_reseed_failures == 0


@pytest.mark.asyncio
async def test_a_shadow_reseed_that_fails_or_raises_is_counted():
    shadow = make(MODE_SHADOW)
    outcomes = iter([False, RuntimeError("seed broke")])

    async def prepare():
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    shadow.prepare_recovery = prepare
    await shadow._run_shadow_reseed("refused")
    await shadow._run_shadow_reseed("raised")
    assert shadow.shadow_reseed_failures == 2


@pytest.mark.parametrize("with_decisions", [True, False])
@pytest.mark.asyncio
async def test_recovery_drains_the_rings_reseeds_the_stopped_kernel_and_restarts_its_threads(
    monkeypatch, with_decisions
):
    assembly = make(drive="thread", kernel_cpu=2)
    stack = assembly.stack
    if not with_decisions:
        stack.engine.decisions = None
    log = assembly.log
    monkeypatch.setattr(
        "hft_platform.hotpath.snapshot.seed_strategy",
        lambda engine, strategy, positions, ingress: log.append(
            ("seed", engine is stack.engine, ingress is stack.ingress)
        ),
    )
    monkeypatch.setattr("hft_platform.hotpath.control.reset_fault", lambda ctl, g: log.append("reset_fault"))
    pending = asyncio.get_running_loop().create_future()
    pending.set_result(None)
    assembly._dispatch_tasks.add(pending)
    assembly._mismatch_pending = True
    assembly.arm_generation = 3
    assert await assembly.prepare_recovery() is True
    assert log == [
        "engine.stop",
        ("consumer.stop", False),
        "consumer.abort_remaining",
        ("seed", True, True),
        "reset_fault",
        "publisher.publish",
        ("engine.start", 2),
        "consumer.start",
    ]
    rings = (stack.engine.events, stack.engine.feedback) + ((stack.engine.decisions,) if with_decisions else ())
    for ring in rings:
        assert ring.cursors[TAIL] == ring.cursors[HEAD]
    assert stack.comparator.resets == 1
    assert assembly._seeded_generation == 3
    assert not assembly._mismatch_pending
    assert not assembly._seeding
    del log[:]
    assert await assembly.prepare_recovery() is True
    assert log == []


@pytest.mark.asyncio
async def test_recovery_refuses_without_a_stack_ingress_or_position_store_and_when_stopped_midway():
    assert await make(stack=False).prepare_recovery() is False
    assert await make(ingress=False).prepare_recovery() is False
    bare = make()
    bare.position_store = None
    assert await bare.prepare_recovery() is False
    stopped = make()
    stopped._stop.set()
    assert await stopped.prepare_recovery() is False
    assert stopped.log == ["engine.stop", ("consumer.stop", False), "consumer.abort_remaining"]
    assert stopped.stack.comparator.resets == 0
    assert not stopped._seeding


def test_feedback_is_dropped_while_reseeding_or_unbuilt_and_a_refusing_ring_disarms():
    assembly = make()
    loop = FakeLoop()
    assembly._loop = loop
    ingress = assembly.stack.ingress
    assembly._seeding = True
    assert assembly._feedback(L.FBK_GAP, SYMBOL) is True
    assert ingress.calls == []
    assembly._seeding = False
    assert assembly._feedback(L.FBK_GAP, OTHER) is False
    assert assembly._feedback(L.FBK_GAP, SYMBOL, v0=3) is True
    assert ingress.calls == [(L.FBK_GAP, SYMBOL, {"v0": 3})]
    ingress.accept = False
    assembly.stack.engine.ctl[risk.K_TRADING_ENABLED] = 1
    assert assembly._feedback(L.FBK_GAP, SYMBOL) is False
    assert assembly.stack.engine.ctl[risk.K_TRADING_ENABLED] == 0
    assert [args for _fn, args in loop.calls] == [("feedback_ring_full",)]
    assert make(ingress=False)._feedback(L.FBK_GAP, SYMBOL) is False
    assert make(stack=False)._feedback(L.FBK_GAP, SYMBOL) is False


def test_reseed_replays_position_pending_quotes_clock_and_tracking_of_every_symbol():
    assembly = make(symbols=(SYMBOL, OTHER))
    strategy = assembly.strategy
    strategy._local_pos = {SYMBOL: 2}
    strategy._pending_buy = {SYMBOL: 1}
    strategy._pending_sell = {OTHER: 3}
    strategy._last_bid = {SYMBOL: 100_000}
    strategy._last_ask = {SYMBOL: 100_100}
    strategy._last_quote_ns = {SYMBOL: 777}
    strategy._inflight_buy_oids = {OTHER: {"buy-1"}}
    strategy._active_sell_oid = {SYMBOL: "sell-1"}
    assembly.position_store.net = {SYMBOL: 4, OTHER: -1}
    assert assembly.reseed() is True
    calls = assembly.stack.ingress.calls
    assert calls[:7] == [
        (L.FBK_CTX_POS, SYMBOL, {"v0": 4}),
        (L.FBK_NET_POS, SYMBOL, {"v0": 4}),
        (L.FBK_R47_POSITION, SYMBOL, {"v0": 2}),
        (L.FBK_R47_PENDING, SYMBOL, {"v0": 1, "v1": 0}),
        (L.FBK_R47_QUOTES, SYMBOL, {"v0": 100_000, "v1": 100_100}),
        (L.FBK_R47_CLOCK, SYMBOL, {"v0": 777}),
        (L.FBK_TRACKED, SYMBOL, {"v0": 0, "v1": 1}),
    ]
    assert calls[7:] == [
        (L.FBK_CTX_POS, OTHER, {"v0": -1}),
        (L.FBK_NET_POS, OTHER, {"v0": -1}),
        (L.FBK_R47_POSITION, OTHER, {"v0": -1}),
        (L.FBK_R47_PENDING, OTHER, {"v0": 0, "v1": 3}),
        (L.FBK_R47_QUOTES, OTHER, {"v0": 0, "v1": 0}),
        (L.FBK_R47_CLOCK, OTHER, {"v0": 0}),
        (L.FBK_TRACKED, OTHER, {"v0": 1, "v1": 0}),
    ]


def test_reseed_refuses_when_nothing_is_built_the_feedback_ring_is_too_full_or_positions_are_unknown():
    assert make(stack=False).reseed() is False
    assert make(ingress=False).reseed() is False
    no_positions = make()
    no_positions.position_store = None
    assert no_positions.reseed() is False
    crowded = make()
    crowded.stack.engine.feedback = FakeRing(capacity=8, queued=2)
    assert crowded.reseed() is False
    assert crowded.stack.ingress.calls == []


def quote(symbol=SYMBOL, kind=None):
    event = MagicMock(spec=kind or BidAskEvent)
    event.symbol = symbol
    return event


@pytest.mark.asyncio
async def test_before_event_hands_quotes_to_the_ingress_and_returns_the_sell_orders_for_stats():
    assembly = make(MODE_SHADOW)
    stack = assembly.stack
    event = quote()
    assert assembly.before_event(event) is None
    assert stack.ingress.markets == [(event, False)]
    assert assembly._loop is asyncio.get_running_loop()
    stack.packer = None
    assembly.before_event(event)
    assert stack.ingress.markets[-1] == (event, True)
    assembly._seeding = True
    assembly.before_event(event)
    assert stack.ingress.markets[-1] == (event, False)
    assembly._seeding = False
    assert assembly.before_event(quote(OTHER)) is None
    assert len(stack.ingress.markets) == 3
    stats = quote(SYMBOL, LOBStatsEvent)
    assembly.strategy._inflight_sell_oids = {SYMBOL: ["a", "b"]}
    stack.engine.set_clock, stack.engine.drain = Mock(), Mock()
    assert assembly.before_event(stats) == {"a", "b"}
    stack.engine.drain.assert_called_once_with()
    decided, wall_ns = assembly.strategy._decision_clock
    assert decided is stats
    assert stack.engine.set_clock.call_args.args[0] == wall_ns
    assembly.strategy._active_sell_oid = {SYMBOL: "c"}
    assert assembly.before_event(stats) == {"a", "b", "c"}
    assert make(MODE_SHADOW, stack=False).before_event(event) is None


@pytest.mark.asyncio
async def test_before_event_in_enforce_disarms_on_a_policy_block_a_closed_phase_or_a_refused_row():
    assembly = make()
    ctl = assembly.stack.engine.ctl
    ctl[risk.K_TRADING_ENABLED] = 1
    event = quote()
    assert assembly.before_event(event, eligible=False) is None
    assert ctl[risk.K_TRADING_ENABLED] == 0
    assert assembly.stack.ingress.markets == []
    ctl[risk.K_TRADING_ENABLED] = 1
    generation = assembly.arm_generation
    assembly.before_event(event, track_gate=SimpleNamespace(get_phase=lambda symbol: SimpleNamespace(name="OPEN")))
    assert assembly.arm_generation == generation
    assembly.before_event(event, track_gate=SimpleNamespace(get_phase=lambda symbol: SimpleNamespace(name="CLOSED")))
    assert assembly.arm_generation > generation
    assert len(assembly.stack.ingress.markets) == 2
    assembly.stack.ingress.market_ok = False
    before = assembly.arm_generation
    assembly.before_event(event)
    assert assembly.arm_generation > before
    shadow = make(MODE_SHADOW)
    assert shadow.before_event(event, eligible=False) is None
    assert len(shadow.stack.ingress.markets) == 1


@pytest.mark.asyncio
async def test_before_event_recovers_a_pending_mismatch_before_looking_at_the_event():
    assembly = make()
    escalations = []
    assembly.recovery = SimpleNamespace(escalate=escalations.append)
    assembly._mismatch_pending = True
    assembly.before_event(quote())
    assert escalations == ["hotpath_lockstep:pending_reseed"]
    escalations.clear()
    assembly._seeding = True
    assembly.before_event(quote())
    assert escalations == []


@pytest.mark.asyncio
async def test_a_failing_legacy_hook_is_counted_and_disarms_in_shadow():
    assembly = make(MODE_SHADOW)
    assembly._shadow_task = SimpleNamespace(done=lambda: False)
    assembly.strategy._inflight_sell_oids = None
    ctl = assembly.stack.engine.ctl
    ctl[risk.K_TRADING_ENABLED] = 1
    assert assembly.before_event(quote(SYMBOL, LOBStatsEvent)) is None
    assert assembly.shadow_hook_errors == 1
    assert ctl[risk.K_TRADING_ENABLED] == 0
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_a_failing_legacy_hook_propagates_in_enforce():
    assembly = make(MODE_ENFORCE)
    assembly.strategy._inflight_sell_oids = None
    with pytest.raises(AttributeError):
        assembly.before_event(quote(SYMBOL, LOBStatsEvent))
    assert assembly.shadow_hook_errors == 0


def lob(symbol=SYMBOL, normalizer_seq=0, tap_seq=0):
    event = quote(symbol, LOBStatsEvent)
    event.normalizer_seq = normalizer_seq
    event.tap_seq = tap_seq
    return event


NEW_SELL = (0, 0, SYMBOL, 0, int(IntentType.NEW), int(Side.SELL), 105_000, 1, 0, "")


def cancel_of(target):
    return (0, 0, SYMBOL, 0, int(IntentType.CANCEL), int(Side.BUY), 0, 0, 0, target)


def object_intent(kind, side=0, price=0, qty=0, target=""):
    return SimpleNamespace(intent_type=kind, side=side, price=price, qty=qty, target_order_id=target)


def test_lockstep_records_each_decision_by_the_sequence_the_kernel_keyed_it_with():
    assembly = make(MODE_SHADOW)
    stack = assembly.stack
    stack.packer = None
    intents = [NEW_SELL, object_intent(int(IntentType.NEW), 0, 99_000, 2), object_intent(int(IntentType.AMEND))]
    assert assembly.after_strategy(assembly.strategy, lob(normalizer_seq=41), intents, ()) is False
    assert stack.comparator.expected_calls == [(41, 0, ((r47.IBK_NEW, 1, 105_000, 1), (r47.IBK_NEW, 0, 99_000, 2)))]
    stack.packer = SimpleNamespace(symbol_ids=stack.engine.symbol_ids)
    assembly.after_strategy(assembly.strategy, lob(tap_seq=77), intents[:1], ())
    assert stack.comparator.expected_calls[-1][0] == 77
    assembly.after_strategy(assembly.strategy, lob(tap_seq=0), intents[:1], ())
    assert assembly.lockstep_untapped == 1
    assert len(stack.comparator.expected_calls) == 2
    assert assembly.strategy.feedbacks == []
    assert assembly.after_strategy(object(), lob(tap_seq=5), intents, ()) is False
    assert assembly.after_strategy(assembly.strategy, lob(OTHER, tap_seq=5), intents, ()) is False
    assert make(MODE_SHADOW, ingress=False).after_strategy(assembly.strategy, lob(tap_seq=5), intents, ()) is False
    assert assembly.shadow_hook_errors == 0


def test_enforce_releases_the_pending_slot_of_every_new_the_kernel_never_saw():
    assembly = make()
    stack = assembly.stack
    cancel = cancel_of("old-order")
    assert assembly.after_strategy(assembly.strategy, lob(tap_seq=0), [NEW_SELL, cancel], {"old-order"}) is True
    assert assembly.lockstep_untapped == 1
    assert released(assembly) == [(SYMBOL, 1, "HOTPATH_NOT_SENT")]
    assert feedback_kinds(assembly) == [L.FBK_RISK_FEEDBACK]
    assert stack.comparator.expected_calls == []
    assert assembly._cancel_targets == {}


def test_enforce_queues_cancel_targets_per_side_and_expects_the_decisions_when_trading_is_armed():
    assembly = make()
    stack = assembly.stack
    stack.engine.ctl[risk.K_TRADING_ENABLED] = 1
    intents = [NEW_SELL, cancel_of("sell-1"), cancel_of("buy-1"), cancel_of("sell-2")]
    assert assembly.after_strategy(assembly.strategy, lob(tap_seq=9), intents, {"sell-1", "sell-2"}) is True
    assert {key: list(queue) for key, queue in assembly._cancel_targets.items()} == {
        (SYMBOL, 1): [("sell-1", "sell-2")],
        (SYMBOL, 0): [("buy-1",)],
    }
    sequence, symbol, decisions = stack.comparator.expected_calls[0]
    assert (sequence, symbol) == (9, 0)
    assert decisions == (
        (r47.IBK_NEW, 1, 105_000, 1),
        (r47.IBK_CANCEL, 1, 0, 0),
        (r47.IBK_CANCEL, 0, 0, 0),
        (r47.IBK_CANCEL, 1, 0, 0),
    )
    assert assembly.strategy.feedbacks == []


def test_enforce_stops_tracking_cancels_at_capacity_and_releases_news_when_disarmed_or_seeding():
    assembly = make()
    stack = assembly.stack
    stack.engine.ctl[risk.K_TRADING_ENABLED] = 0
    assembly._cancel_targets[(SYMBOL, 1)] = deque([("x",)] * 10_000)
    generation = assembly.arm_generation
    assembly.after_strategy(assembly.strategy, lob(tap_seq=9), [NEW_SELL, cancel_of("sell-1")], {"sell-1"})
    assert len(assembly._cancel_targets[(SYMBOL, 1)]) == 10_000
    assert assembly.arm_generation > generation
    assert released(assembly) == [(SYMBOL, 1, "HOTPATH_NOT_SENT")]
    assembly.strategy.feedbacks.clear()
    assembly._seeding = True
    assembly.after_strategy(assembly.strategy, lob(tap_seq=10), [NEW_SELL], ())
    assert len(stack.comparator.expected_calls) == 1
    assert released(assembly) == [(SYMBOL, 1, "HOTPATH_NOT_SENT")]


def test_risk_feedback_is_forwarded_with_its_approval_and_missing_side_flags():
    assembly = make()
    ingress = assembly.stack.ingress
    base = {"intent_id": 1, "symbol": SYMBOL, "reason_code": "x", "timestamp_ns": 1}
    assembly.on_risk_feedback(RiskFeedback(strategy_id="other", **base))
    assert ingress.calls == []
    assembly.on_risk_feedback(RiskFeedback(strategy_id=STRATEGY_ID, side=Side.SELL, was_approved=True, **base))
    assembly.on_risk_feedback(RiskFeedback(strategy_id=STRATEGY_ID, side=None, **base))
    assert ingress.calls == [
        (L.FBK_RISK_FEEDBACK, SYMBOL, {"side": 1, "flags": L.FBF_WAS_APPROVED}),
        (L.FBK_RISK_FEEDBACK, SYMBOL, {"side": 0, "flags": L.FBF_SIDE_NONE}),
    ]


def order_event(order_id="o-1", status=OrderStatus.FILLED, strategy_id=STRATEGY_ID, remaining=0, client="c-1", **extra):
    return OrderEvent(
        order_id=order_id,
        strategy_id=strategy_id,
        symbol=SYMBOL,
        status=status,
        submitted_qty=3,
        filled_qty=3 - remaining,
        remaining_qty=remaining,
        price=100_000,
        side=Side.SELL,
        ingest_ts_ns=1,
        broker_ts_ns=1,
        client_order_id=client,
        **extra,
    )


def fill_event(order_id="o-1", qty=2, strategy_id=STRATEGY_ID):
    return FillEvent(
        fill_id="f",
        account_id="a",
        order_id=order_id,
        strategy_id=strategy_id,
        symbol=SYMBOL,
        side=Side.SELL,
        qty=qty,
        price=100_000,
        fee=0,
        tax=0,
        ingest_ts_ns=1,
        match_ts_ns=1,
    )


def test_a_gap_feeds_the_first_symbol_and_an_own_order_or_fill_refreshes_its_tracking():
    assembly = make(symbols=(SYMBOL, OTHER))
    ingress = assembly.stack.ingress
    assembly.after_event(GapEvent(missed_count=1, first_missed_seq=1, last_missed_seq=1, ts=1))
    assert ingress.calls == [(L.FBK_GAP, SYMBOL, {})]
    assembly.after_event(order_event(strategy_id="other"))
    assembly.after_event(fill_event(strategy_id="other"))
    assert len(ingress.calls) == 1
    assembly.after_event(order_event())
    assembly.after_event(fill_event())
    assert [call[0] for call in ingress.calls] == [L.FBK_GAP, L.FBK_TRACKED, L.FBK_TRACKED]
    assembly.after_event(object())
    assert len(ingress.calls) == 3
    make(stack=False).after_event(GapEvent(missed_count=1, first_missed_seq=1, last_missed_seq=1, ts=1))


def test_an_applied_fill_feeds_the_kernel_with_the_fill_and_the_resulting_position():
    assembly = make()
    assembly.position_store.net = {SYMBOL: -2}
    assembly.on_fill_applied(fill_event(strategy_id="other"))
    assert assembly._fills_applied == {}
    assembly.on_fill_applied(fill_event(qty=2))
    assembly.on_fill_applied(fill_event(qty=1))
    assert assembly._fills_applied == {"o-1": 3}
    assert assembly.stack.ingress.calls[:2] == [
        (L.FBK_FILL, SYMBOL, {"side": 1, "qty": 2}),
        (L.FBK_NET_POS, SYMBOL, {"v0": -2}),
    ]


def test_fill_tracking_evicts_a_completed_order_at_capacity_and_disarms_when_none_is_complete():
    assembly = make()
    loop = FakeLoop()
    assembly._loop = loop
    assembly._fills_applied = {f"old-{i}": 1 for i in range(10_000)}
    assembly.on_fill_applied(fill_event(order_id="new"))
    assert "new" not in assembly._fills_applied
    assert [args for _fn, args in loop.calls] == [("fill_tracking_capacity",)]
    assembly._terminal_seen = {"old-7": None}
    assembly.on_fill_applied(fill_event(order_id="new", qty=2))
    assert "old-7" not in assembly._fills_applied
    assert assembly._fills_applied["new"] == 2
    assert len(assembly._fills_applied) == 10_000


def test_a_terminal_waits_for_the_fills_it_reports_and_is_released_exactly_once():
    assembly = make()
    ingress = assembly.stack.ingress
    assembly.strategy._ttl_released_keys = {"c-ttl"}
    assembly.on_order_terminal(order_event(strategy_id="other"), 0)
    assembly.on_order_terminal(order_event(status=OrderStatus.SUBMITTED), 0)
    assembly.on_order_terminal(order_event(rejected_operation="cancel"), 0)
    assert ingress.calls == []
    assembly.on_order_terminal(order_event(remaining=1), 2)
    assert assembly._terminals_pending["o-1"][1] == 2
    assembly.on_order_terminal(order_event(remaining=1), 3)
    assert assembly._terminals_pending["o-1"][1] == 3
    assembly.on_fill_applied(fill_event(qty=2))
    assert "o-1" in assembly._terminals_pending
    assembly.on_fill_applied(fill_event(qty=1))
    assert assembly._terminals_pending == {}
    assert ingress.calls[-1] == (L.FBK_TERMINAL, SYMBOL, {"side": 1, "remaining": 1, "flags": 0})
    count = len(ingress.calls)
    assembly.on_order_terminal(order_event(remaining=1), 0)
    assert len(ingress.calls) == count
    assembly.on_order_terminal(order_event(order_id="o-2", client="c-ttl", remaining=-5), 0)
    assert ingress.calls[-1] == (L.FBK_TERMINAL, SYMBOL, {"side": 1, "remaining": 0, "flags": L.FBF_SKIP_DECREMENT})


def test_terminal_tracking_is_bounded_and_forgets_the_oldest_completed_order():
    assembly = make()
    loop = FakeLoop()
    assembly._loop = loop
    assembly._terminals_pending = {f"p-{i}": (None, 5) for i in range(10_000)}
    assembly.on_order_terminal(order_event(order_id="fresh"), 99)
    assert "fresh" not in assembly._terminals_pending
    assert [args for _fn, args in loop.calls] == [("terminal_tracking_capacity",)]
    assembly._terminals_pending = {}
    assembly._terminal_seen = {f"t-{i}": None for i in range(10_000)}
    assembly._fills_applied = {"t-0": 4}
    assembly.on_order_terminal(order_event(order_id="late"), 0)
    assert "t-0" not in assembly._terminal_seen
    assert "t-0" not in assembly._fills_applied
    assert "late" in assembly._terminal_seen
    assert len(assembly._terminal_seen) == 10_000


@pytest.mark.parametrize("shadow_drive", [asm.SHADOW_DRIVE_LOOP, asm.SHADOW_DRIVE_TAP])
def test_an_unconfirmed_cancel_releases_in_shadow_and_is_only_counted_in_enforce(shadow_drive):
    shadow = make(MODE_SHADOW, shadow_drive=shadow_drive)
    shadow.on_terminal_unconfirmed(order_event(strategy_id="other"), order_quantity=None, cancel_quantity=None)
    assert shadow.terminals_unconfirmed == 0
    event = order_event(status=OrderStatus.CANCELLED, remaining=3)
    shadow.on_terminal_unconfirmed(event, order_quantity=None, cancel_quantity=0)
    shadow.on_terminal_unconfirmed(
        order_event(order_id="o-2", status=OrderStatus.CANCELLED, remaining=3), order_quantity=None, cancel_quantity=0
    )
    assert shadow.terminals_unconfirmed == 2
    assert shadow._unconfirmed_shapes == {(None, 0)}
    if shadow_drive == asm.SHADOW_DRIVE_LOOP:  # Released when the runner delivers the event to R47, not before.
        assert shadow.stack.ingress.calls == []
        for order_id in ("o-1", "o-2"):
            shadow._execution_delivered(order_event(order_id=order_id, status=OrderStatus.CANCELLED, remaining=3))
    assert [call[0] for call in shadow.stack.ingress.calls] == [L.FBK_TERMINAL, L.FBK_TERMINAL]
    enforce = make()
    for index in range(20):
        enforce.on_terminal_unconfirmed(event, order_quantity=index, cancel_quantity=None)
    assert enforce.terminals_unconfirmed == 20
    assert len(enforce._unconfirmed_shapes) == 16
    assert enforce.stack.ingress.calls == []


def test_a_rebind_of_another_family_is_ignored_and_a_second_start_is_refused(monkeypatch):
    assembly = make(stack=False)
    assembly.strategy.contract_families = ("mine",)
    assembly.on_family_rebind(SimpleNamespace(family="theirs"))
    assert assembly._requested == 0
    monkeypatch.setattr(assembly, "_run", lambda: None)
    assembly.start()
    with pytest.raises(RuntimeError, match="already started"):
        assembly.start()
    assembly._thread.join(5)
    assert assembly.alive_threads == []


def test_idle_draining_is_skipped_when_stopped_or_busy_and_a_failing_drain_latches_the_ingress_fault():
    assembly = make()
    ctl = assembly.stack.engine.ctl
    assembly._stop.set()
    assembly._drain_idle()
    assert assembly.log == []
    assembly._stop.clear()
    with assembly._ingress_lock:
        worker = threading.Thread(target=assembly._drain_idle)
        worker.start()
        worker.join(5)
    assert assembly.log == []
    assembly._drain_idle()
    assert assembly.log == [("engine.drain", asm.INLINE_BATCH, asm.INLINE_BATCH)]
    assert ctl[risk.K_INGRESS_FAULT] == 0
    assembly.stack.engine.fail.add("drain")
    assembly._drain_idle()
    assert ctl[risk.K_INGRESS_FAULT] == 1
    assert assembly.ingress_errors == 1
    assembly.stack = None
    assembly._drain_idle()


class ScriptedWake:
    def __init__(self, assembly, script):
        self.assembly = assembly
        self.script = list(script)
        self.waits = []

    def wait(self, timeout):
        self.waits.append(timeout)
        if not self.script:
            self.assembly._stop.set()
            return False
        return self.script.pop(0)

    def clear(self):
        return None

    def set(self):
        return None


def test_the_assembly_loop_reanchors_publishes_and_feeds_the_lockstep_each_period():
    assembly = make(drive="thread")
    assembly._wake = ScriptedWake(assembly, [False])
    loop = FakeLoop()
    assembly._loop = loop
    assembly._mismatch_pending = True
    assembly._run()
    stack = assembly.stack
    assert assembly._wake.waits[0] == asm.REANCHOR_PERIOD_S
    assert assembly.log == ["engine.reanchor", "publisher.publish"]
    assert stack.comparator.consumed == [stack.engine.rows]
    assert assembly._reseed_scheduled
    assert [(fn.__name__, args) for fn, args in loop.calls] == [("_recover_mismatch", ("pending_reseed",))]


def test_the_assembly_loop_skips_the_kernel_while_reseeding_and_disarms_when_the_reanchor_fails():
    assembly = make(drive="thread")
    assembly._wake = ScriptedWake(assembly, [False])
    assembly._seeding = True
    assembly._run()
    assert assembly.log == []
    failing = make(drive="thread")
    failing._wake = ScriptedWake(failing, [False])
    failing.stack.engine.fail.add("reanchor")
    failing._run()
    assert failing.reanchor_errors == 1
    assert failing.arm_generation == 1


def test_the_assembly_loop_survives_a_failing_reconcile_and_drains_the_ingress_while_inline():
    assembly = make(drive="inline")
    assembly._wake = ScriptedWake(assembly, [True])

    def broken():
        raise RuntimeError("symbols changed badly")

    assembly.reconcile = broken
    assembly._run()
    assert assembly._wake.waits[0] == asm.FEEDBACK_PERIOD_S
    assert ("engine.drain", asm.INLINE_BATCH, asm.INLINE_BATCH) in assembly.log
    escaped = make(drive="inline")
    escaped._wake = ScriptedWake(escaped, [False])

    def drain_escapes():
        raise RuntimeError("lock poisoned")

    escaped._drain_idle = drain_escapes
    escaped._run()
    assert escaped.ingress_errors == 1
    assert escaped.arm_generation >= 1


def test_reconcile_does_nothing_when_stopped_or_already_matching_and_reports_a_teardown_failure():
    assembly = make()
    assembly._stop.set()
    assert assembly.reconcile() is False
    assembly._stop.clear()
    assembly.request_symbols((SYMBOL,))
    assert assembly.reconcile() is False
    assert assembly._applied == 1
    assembly.stack.consumer.fail.add("stop")
    assembly.request_symbols((OTHER,))
    with pytest.raises(HotpathShutdownError, match="consumer"):
        assembly.reconcile()
    assert assembly.stack is None


def test_enforce_consumer_callbacks_release_abort_cancel_and_flag_what_the_kernel_hands_back():
    assembly = make()
    assembly.risk_engine = object()
    engine = assembly.stack.engine
    kwargs, dispatcher, aborts, others = assembly._consumer_kwargs((SYMBOL,), engine)
    assert isinstance(dispatcher, asm.RefusingDispatcher)
    assert kwargs["spin_ns"] == 0
    assert "recorder" not in kwargs
    loop = FakeLoop()
    assembly._loop = loop
    kwargs["on_abort"](SimpleNamespace(sym=0, side=1))
    assert aborts.count == 1
    assert loop.calls[-1] == (assembly._apply_kernel_release, (SYMBOL, 1, False))
    fields = np.zeros(L.CMD_WIDTH, dtype=np.int64)
    fields[L.CMD_SYM] = 0
    fields[L.CMD_SIDE] = 1
    fields[L.CMD_KIND] = L.OP_REJECT
    kwargs["on_other"](fields)
    assert loop.calls[-1] == (assembly._apply_kernel_release, (SYMBOL, 1, True))
    for kind in (L.OP_CANCEL_SIDE, L.OP_CANCEL_SIDE_STALE):
        fields[L.CMD_KIND] = kind
        kwargs["on_other"](fields)
        assert loop.calls[-1] == (assembly._cancel_side, (SYMBOL, 1))
    count = len(loop.calls)
    fields[L.CMD_KIND] = L.OP_NEW
    kwargs["on_other"](fields)
    assert len(loop.calls) == count
    assert others.count == 4
    generation = assembly.arm_generation
    fields[L.CMD_KIND] = L.OP_SLOW_INTENT
    kwargs["on_other"](fields)
    assert assembly.arm_generation > generation
    count = len(loop.calls)
    assembly._loop = None
    fields[L.CMD_KIND] = L.OP_CANCEL_SIDE
    kwargs["on_other"](fields)
    assert len(loop.calls) == count


def test_enforce_without_an_adapter_refuses_and_with_one_dispatches_on_the_loop_and_shadow_records_windows():
    enforce = make()
    enforce.order_adapter = object()
    _, dispatcher, _, _ = enforce._consumer_kwargs((SYMBOL,), enforce.stack.engine)
    assert dispatcher == enforce._dispatch
    shadow = make(MODE_SHADOW, drive="thread")
    kwargs, dispatcher, _, _ = shadow._consumer_kwargs((SYMBOL,), shadow.stack.engine)
    assert isinstance(dispatcher, asm.ShadowDispatcher)
    assert kwargs["recorder"] is not None
    assert "spin_ns" not in kwargs


def command(side=Side.BUY):
    return SimpleNamespace(intent=SimpleNamespace(symbol=SYMBOL, side=side))


def test_dispatch_refuses_without_a_live_loop_or_a_free_slot_and_hands_the_command_to_the_loop_otherwise():
    assembly = make()
    with pytest.raises(DispatchNotSent, match="loop unavailable"):
        assembly._dispatch(command())
    assembly._loop = FakeLoop(closed=True)
    with pytest.raises(DispatchNotSent, match="loop unavailable"):
        assembly._dispatch(command())
    loop = FakeLoop()
    assembly._loop = loop
    assembly._stop.set()
    with pytest.raises(DispatchNotSent, match="loop unavailable"):
        assembly._dispatch(command())
    assembly._stop.clear()
    assembly._dispatch_slots = threading.BoundedSemaphore(1)
    cmd = command()
    assembly.arm_generation = 4
    assembly._dispatch(cmd)
    assert loop.calls == [(assembly._schedule_dispatch, (cmd, 4))]
    with pytest.raises(DispatchNotSent, match="capacity"):
        assembly._dispatch(cmd)
    assert loop.calls[-1][0] == assembly._recover_mismatch
    assembly._dispatch_slots.release()
    assembly._loop = FakeLoop(refuse=True)
    with pytest.raises(DispatchNotSent, match="loop closed"):
        assembly._dispatch(cmd)
    assert assembly._dispatch_slots.acquire(blocking=False)


def armed(assembly, command_=None):
    ctl = assembly.stack.engine.ctl
    ctl[risk.K_TRADING_ENABLED] = 1
    ctl[risk.K_SG_STATE] = 0
    ctl[risk.K_JOURNAL_FULL] = 0
    ctl[risk.K_INGRESS_FAULT] = 0
    admission = SimpleNamespace(admit=MagicMock(return_value=(True, "ok")))
    assembly.risk_engine = SimpleNamespace(admission=admission)
    assembly.order_adapter = SimpleNamespace(execute_with_outcome=AsyncMock())
    return admission


@pytest.mark.parametrize(
    "spoil",
    [
        lambda a: a._stop.set(),
        lambda a: setattr(a, "_mismatch_pending", True),
        lambda a: setattr(a, "stack", None),
        lambda a: setattr(a, "arm_generation", 9),
        lambda a: a.stack.engine.ctl.__setitem__(risk.K_JOURNAL_FULL, 1),
        lambda a: a.stack.engine.ctl.__setitem__(risk.K_INGRESS_FAULT, 1),
        lambda a: a.stack.engine.ctl.__setitem__(risk.K_TRADING_ENABLED, 0),
        lambda a: a.stack.engine.ctl.__setitem__(risk.K_SG_STATE, 3),
        lambda a: a.stack.engine.ctl.__setitem__(risk.K_SG_STATE, -1),
    ],
)
@pytest.mark.asyncio
async def test_an_order_is_released_unsent_when_any_arming_condition_fails_before_admission(spoil):
    assembly = make()
    admission = armed(assembly)
    stack_before = assembly.stack
    spoil(assembly)
    await assembly._dispatch_on_loop(command(Side.SELL), 0)
    assert released(assembly) == [(SYMBOL, 1, "HOTPATH_NOT_SENT")]
    if assembly.stack is not None:
        assert stack_before.ingress.calls[-1][0] == L.FBK_RISK_FEEDBACK
    admission.admit.assert_not_called()
    assembly.order_adapter.execute_with_outcome.assert_not_called()


@pytest.mark.asyncio
async def test_an_armed_order_goes_through_admission_to_the_adapter_and_is_released_when_refused():
    assembly = make()
    admission = armed(assembly)
    cmd = command()
    await assembly._dispatch_on_loop(cmd, 0)
    admission.admit.assert_called_once_with(cmd)
    assembly.order_adapter.execute_with_outcome.assert_awaited_once_with(cmd)
    assert released(assembly) == []
    admission.admit.return_value = (False, "limit")
    await assembly._dispatch_on_loop(cmd, 0)
    assert assembly.order_adapter.execute_with_outcome.await_count == 1
    assert released(assembly) == [(SYMBOL, 0, "HOTPATH_NOT_SENT")]
    assembly.risk_engine = SimpleNamespace()
    loop = FakeLoop()
    assembly._loop = loop
    await assembly._dispatch_on_loop(cmd, 0)
    assert len(released(assembly)) == 2
    assert [args for _fn, args in loop.calls] == [("admission_missing",)]


@pytest.mark.asyncio
async def test_a_scheduled_dispatch_becomes_a_tracked_task_and_a_stopped_one_is_released_unsent():
    assembly = make()
    armed(assembly)
    assembly._dispatch_slots = threading.BoundedSemaphore(2)
    assembly._dispatch_slots.acquire()
    cmd = command()
    assembly._schedule_dispatch(cmd, 0)
    assert len(assembly._dispatch_tasks) == 1
    await asyncio.gather(*tuple(assembly._dispatch_tasks))
    await asyncio.sleep(0)
    assert assembly._dispatch_tasks == set()
    assembly.order_adapter.execute_with_outcome.assert_awaited_once_with(cmd)
    assert assembly._dispatch_slots.acquire(blocking=False)
    assembly._dispatch_slots.release()
    assembly._dispatch_slots.acquire()
    assembly._stop.set()
    assembly._schedule_dispatch(cmd, 0)
    assert released(assembly) == [(SYMBOL, 0, "HOTPATH_NOT_SENT")]
    assert assembly._dispatch_tasks == set()


@pytest.mark.asyncio
async def test_a_dispatch_task_that_raised_disarms_and_a_cancelled_one_does_not():
    assembly = make()
    loop = FakeLoop()
    assembly._loop = loop
    assembly._dispatch_slots = threading.BoundedSemaphore(2)
    real_loop = asyncio.get_running_loop()
    failed = real_loop.create_future()
    failed.set_exception(RuntimeError("adapter exploded"))
    cancelled = real_loop.create_future()
    cancelled.cancel()
    assembly._dispatch_slots.acquire()
    assembly._dispatch_slots.acquire()
    assembly._dispatch_tasks.update((failed, cancelled))
    assembly._dispatch_done(cancelled)
    assert loop.calls == []
    assembly._dispatch_done(failed)
    assert [args for _fn, args in loop.calls] == [("dispatch_error",)]
    assert assembly._dispatch_tasks == set()
    assert assembly._dispatch_slots.acquire(blocking=False)
    assembly._dispatch_slots.release()


@pytest.mark.asyncio
async def test_a_kernel_cancel_cancels_each_tracked_order_through_the_adapter_with_a_halt_state_command():
    assembly = make()
    assembly.order_adapter = SimpleNamespace(execute_with_outcome=AsyncMock())
    loop = FakeLoop()
    assembly._loop = loop
    assembly._cancel_side(SYMBOL, 1)
    assert [args for _fn, args in loop.calls] == [("cancel_targets_missing",)]
    assembly._cancel_targets[(SYMBOL, 1)] = deque([("sell-1", "sell-2")])
    assembly._cancel_side(SYMBOL, 1)
    await asyncio.gather(*tuple(assembly._dispatch_tasks))
    sent = [call.args[0] for call in assembly.order_adapter.execute_with_outcome.await_args_list]
    assert [c.intent.target_order_id for c in sent] == ["sell-1", "sell-2"]
    assert {c.intent.intent_type for c in sent} == {IntentType.CANCEL}
    assert {c.intent.symbol for c in sent} == {SYMBOL}
    assert {int(c.intent.side) for c in sent} == {1}
    assert {c.storm_guard_state for c in sent} == {StormGuardState.HALT}
    assert len(assembly._cancel_targets[(SYMBOL, 1)]) == 0


@pytest.mark.asyncio
async def test_a_kernel_cancel_stops_at_the_dispatch_capacity_and_is_ignored_when_stopped_or_unwired():
    assembly = make()
    assembly.order_adapter = SimpleNamespace(execute_with_outcome=AsyncMock())
    loop = FakeLoop()
    assembly._loop = loop
    assembly._dispatch_slots = threading.BoundedSemaphore(1)
    assembly._cancel_targets[(SYMBOL, 0)] = deque([("a", "b")])
    assembly._cancel_side(SYMBOL, 0)
    assert [args for _fn, args in loop.calls] == [("dispatch_capacity",)]
    assert assembly.order_adapter.execute_with_outcome.call_count == 1
    await asyncio.gather(*tuple(assembly._dispatch_tasks))
    assembly._cancel_targets[(SYMBOL, 0)] = deque([("c",)])
    assembly._stop.set()
    assembly._cancel_side(SYMBOL, 0)
    assert assembly.order_adapter.execute_with_outcome.call_count == 1
    unwired = make()
    unwired._cancel_side(SYMBOL, 0)
    assert unwired.arm_generation == 0


def test_a_kernel_outcome_without_a_loop_disarms_and_with_one_is_applied_on_the_loop():
    assembly = make()
    ctl = assembly.stack.engine.ctl
    ctl[risk.K_TRADING_ENABLED] = 1
    assembly._kernel_release(SYMBOL, 1, False)
    assert ctl[risk.K_TRADING_ENABLED] == 0
    loop = FakeLoop()
    assembly._loop = loop
    assembly._kernel_release(SYMBOL, 0, True)
    assert loop.calls == [(assembly._apply_kernel_release, (SYMBOL, 0, True))]
    assembly._apply_kernel_release(SYMBOL, 0, True)
    assert assembly.stack.ingress.calls == []
    assembly._apply_kernel_release(SYMBOL, 1, False)
    assert assembly.stack.ingress.calls == [(L.FBK_RISK_FEEDBACK, SYMBOL, {"side": 1})]
    assert [(f.symbol, int(f.side)) for f in assembly.strategy.feedbacks] == [(SYMBOL, 0), (SYMBOL, 1)]


def test_the_journal_epoch_must_be_a_positive_int64_and_a_journal_that_fails_to_start_is_closed(tmp_path):
    for epoch in (0, True, 1 << 63, "7"):
        assembly = make(stack=False, journal_ring_dir=str(tmp_path / "ring"))
        assembly._epoch_source = lambda value=epoch: value
        with pytest.raises(HotpathConfigError, match="positive int64"):
            assembly._ensure_journal()
        assert assembly.journal is None
    closed = []

    class Journal:
        def __init__(self, ring_path, segment_dir, epoch):
            self.ring_path = ring_path

        def start(self):
            raise OSError("segment dir is read-only")

        def close(self, timeout_s=5.0, *, drain=True):
            closed.append(drain)

    assembly = make(stack=False, journal_ring_dir=str(tmp_path / "ring"), journal_segment_dir=str(tmp_path / "seg"))
    assembly._epoch_source = lambda: 7
    assembly._journal_factory = Journal
    with pytest.raises(OSError, match="read-only"):
        assembly._ensure_journal()
    assert closed == [False]
    assert assembly.journal is None


def test_teardown_reports_every_part_that_failed_to_stop_and_still_aborts_what_it_can(monkeypatch):
    assembly = make()
    stack = assembly.stack

    def broken_disarm(engine):
        raise RuntimeError("ctl unreadable")

    monkeypatch.setattr(asm, "_disarm", broken_disarm)
    stack.publisher.fail.add("stop")
    stack.consumer.fail.update({"stop", "abort"})
    stack.engine.fail.add("stop")
    errors = assembly._teardown_parts(stack)
    assert [error.split(":")[0] for error in errors] == ["disarm", "publisher", "consumer", "kernel"]
    assert stack.ingress.closed
    assert "consumer.abort_remaining" not in assembly.log
    stack.consumer.fail.discard("stop")
    errors = assembly._teardown_parts(stack)
    assert [error.split(":")[0] for error in errors][-1] == "abort_remaining"
    assert make(stack=False)._teardown_stack() == []


class FakeThread:
    def __init__(self, alive):
        self.alive = alive

    def join(self, timeout):
        return None

    def is_alive(self):
        return self.alive


class FakeJournalHandle:
    def __init__(self, outcome):
        self.outcome = outcome

    def close(self, timeout_s=5.0, *, drain=True):
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def test_stop_reports_a_thread_a_journal_and_a_cleanup_that_did_not_finish(monkeypatch):
    assembly = make(stack=False)
    assembly._thread = FakeThread(alive=True)
    assembly.journal = FakeJournalHandle(False)
    with pytest.raises(HotpathShutdownError) as raised:
        assembly.stop(0.01)
    assert "assembly thread did not stop" in str(raised.value)
    assert "journal drainer did not stop" in str(raised.value)
    assert assembly.journal is not None
    broken = make(stack=False)
    broken.journal = FakeJournalHandle(RuntimeError("segment lost"))
    broken._journal_epoch = None
    with pytest.raises(HotpathShutdownError, match="journal: RuntimeError"):
        broken.stop(0.01)
    clean = make(stack=False)
    clean.journal = FakeJournalHandle(True)
    clean._journal_epoch = 5

    def refused(directory, name, epoch):
        raise OSError("directory vanished")

    monkeypatch.setattr(asm, "cleanup_stale_journal_rings", refused)
    with pytest.raises(HotpathShutdownError, match="journal cleanup"):
        clean.stop(0.01)
    assert clean.journal is None


def test_boot_needs_exactly_one_r47_strategy_with_families_and_off_builds_nothing():
    with pytest.raises(UnsupportedConfigError, match="found 0"):
        asm._find_r47([])
    twin = SimpleNamespace(strategy_id=STRATEGY_ID, contract_families=("x",))
    with pytest.raises(UnsupportedConfigError, match="found 2"):
        asm._find_r47([twin, twin])
    with pytest.raises(UnsupportedConfigError, match="no contract_families"):
        asm._find_r47([SimpleNamespace(strategy_id=STRATEGY_ID, contract_families=())])
    assert asm._find_r47([twin, SimpleNamespace(strategy_id="other")]) is twin
    built = asm.build_hotpath_assembly(
        settings=None,
        strategies=[twin],
        family_resolver=ContractFamilyResolver(),
        price_scale=lambda _symbol: 10_000,
        config=HotpathConfig(mode=asm.MODE_OFF),
    )
    assert built is None


def test_a_failed_ingest_latches_the_fault_on_the_current_stack_and_is_harmless_without_one():
    assembly = make()
    ctl = assembly.stack.engine.ctl
    assert ctl[risk.K_INGRESS_FAULT] == 0
    assembly._latch_current_ingress_fault()
    assert ctl[risk.K_INGRESS_FAULT] == 1
    assert make(stack=False)._latch_current_ingress_fault() is None


def test_the_assembly_loop_ends_when_the_stop_flag_is_set_during_a_pass():
    assembly = make(drive="thread")
    assembly._wake = ScriptedWake(assembly, [True, True])

    def stop_during_reconcile():
        assembly._stop.set()

    assembly.reconcile = stop_during_reconcile
    assembly._run()
    assert len(assembly._wake.waits) == 1
    assert assembly.log == ["engine.reanchor", "publisher.publish"]


def test_teardown_of_a_stack_without_a_consumer_still_stops_the_kernel():
    assembly = make()
    assembly.stack.consumer = None
    assert assembly._teardown_parts(assembly.stack) == []
    assert assembly.log == ["publisher.stop", "engine.stop"]
    assert assembly.stack.ingress.closed
