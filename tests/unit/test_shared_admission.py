"""SharedAdmission: one pending-exposure admission for the gateway-on and gateway-off paths."""

import asyncio
import random
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderCommand, OrderIntent, Side, StormGuardState
from hft_platform.gateway.channel import IntentEnvelope, LocalIntentChannel
from hft_platform.gateway.dedup import IdempotencyStore
from hft_platform.gateway.exposure import ExposureStore
from hft_platform.gateway.policy import GatewayPolicy
from hft_platform.gateway.service import GatewayService
from hft_platform.risk import admission as adm
from hft_platform.risk.engine import RiskEngine
from hft_platform.risk.pending_exposure import PendingExposureLedger
from hft_platform.risk.storm_guard import StormGuard
from hft_platform.services.bootstrap import SystemBootstrapper


def _intent(intent_id, side, qty=1, intent_type=IntentType.NEW, strategy="s", symbol="TXF"):
    return OrderIntent(
        intent_id, strategy, symbol, intent_type, side, 10_000, qty, TIF.LIMIT, idempotency_key=f"k{intent_id}"
    )


def _cmd(cmd_id, intent):
    return OrderCommand(cmd_id=cmd_id, intent=intent, deadline_ns=0, storm_guard_state=StormGuardState.NORMAL)


def _admission(position=0, limit=1, halted=False, account="acct", journal=None):
    state = {"position": position, "halted": halted, "account": account}
    shared = adm.SharedAdmission(
        account_provider=lambda: state["account"],
        position_provider=lambda symbol, strategy: state["position"],
        limit_provider=lambda strategy: limit,
        reduce_only_provider=lambda strategy: state["halted"],
        journal=journal,
    )
    return shared, state


def test_opposite_working_orders_do_not_net_against_limit():
    shared, _ = _admission(position=0, limit=1)
    decisions = [
        shared.admit(_cmd(1, _intent(1, Side.BUY))),
        shared.admit(_cmd(2, _intent(2, Side.SELL))),
        shared.admit(_cmd(3, _intent(3, Side.SELL))),
        shared.admit(_cmd(4, _intent(4, Side.BUY))),
    ]
    assert decisions == [
        (True, "OK"),
        (True, "OK"),
        (False, adm.R_PENDING_LIMIT),
        (False, adm.R_PENDING_LIMIT),
    ]
    assert shared.pending_quantities("TXF", "s") == (1, 1)


def test_reduce_only_cannot_cross_flat_under_halt():
    shared, _ = _admission(position=1, limit=5, halted=True)
    assert shared.admit(_cmd(1, _intent(1, Side.SELL, qty=2))) == (False, adm.R_PENDING_LIMIT)
    assert shared.admit(_cmd(2, _intent(2, Side.SELL))) == (True, "OK")
    assert shared.admit(_cmd(3, _intent(3, Side.SELL))) == (False, adm.R_PENDING_LIMIT)
    assert shared.admit(_cmd(4, _intent(4, Side.BUY))) == (False, adm.R_PENDING_LIMIT)


def test_unit08_probe_scenario_approves_one_of_two_sells_with_enforce():
    guard = StormGuard(position_provider=lambda _symbol, _strategy: 1)
    guard.trigger_halt("unit08 aggregate exposure probe")
    shared = adm.SharedAdmission(
        account_provider=lambda: "acct",
        position_provider=lambda symbol, strategy: 1,
        limit_provider=lambda strategy: 1,
        reduce_only_provider=lambda strategy: guard.state == StormGuardState.HALT,
    )
    approvals = 0
    for intent_id in (1, 2):
        intent = OrderIntent(intent_id, "s", "X", IntentType.NEW, Side.SELL, 10000, 1)
        approvals += int(guard.validate(intent)[0] and shared.admit(_cmd(intent_id, intent))[0])
    assert approvals == 1
    assert 1 - approvals >= 0


@pytest.mark.parametrize("account", ["", None, 7])
def test_admission_rejects_empty_or_invalid_account(account):
    shared, _ = _admission(account=account)
    assert shared.admit(_cmd(1, _intent(1, Side.BUY))) == (False, adm.R_ACCOUNT_UNAVAILABLE)
    assert len(shared) == 0


def test_admission_rejects_changed_account_after_first_admission():
    shared, state = _admission(limit=5)
    assert shared.admit(_cmd(1, _intent(1, Side.BUY))) == (True, "OK")
    state["account"] = "other"
    assert shared.admit(_cmd(2, _intent(2, Side.BUY))) == (False, adm.R_ACCOUNT_CHANGED)
    assert shared.account == "acct"


def test_admission_rejects_position_provider_failure():
    def broken(symbol, strategy):
        raise RuntimeError("unavailable")

    shared = adm.SharedAdmission(lambda: "acct", broken, lambda s: 1, lambda s: False)
    assert shared.admit(_cmd(1, _intent(1, Side.BUY))) == (False, adm.R_POSITION_UNAVAILABLE)


def test_admission_rejects_amend_and_duplicate_but_passes_cancel():
    shared, _ = _admission(limit=5)
    assert shared.admit(_cmd(1, _intent(1, Side.BUY, intent_type=IntentType.AMEND))) == (False, adm.R_UNSUPPORTED)
    assert shared.admit(_cmd(2, _intent(2, Side.BUY, intent_type=IntentType.CANCEL))) == (True, "OK")
    assert shared.admit(_cmd(3, _intent(3, Side.BUY))) == (True, "OK")
    assert shared.admit(_cmd(3, _intent(3, Side.BUY))) == (False, adm.R_DUPLICATE)


def test_journal_failure_refuses_and_releases_reservation():
    def failing(record):
        if record["op"] == "admit":
            raise OSError("journal full")

    shared, _ = _admission(limit=1, journal=failing)
    assert shared.admit(_cmd(1, _intent(1, Side.BUY))) == (False, adm.R_JOURNAL)
    assert shared.pending_quantities("TXF", "s") == (0, 0)
    assert len(shared) == 0


def test_release_and_terminal_free_reservation_and_fill_settles():
    records = []
    shared, state = _admission(limit=1, journal=records.append)
    assert shared.admit(_cmd(1, _intent(1, Side.BUY)))[0]
    assert shared.release(_cmd(1, _intent(1, Side.BUY)))
    assert not shared.release(_cmd(1, _intent(1, Side.BUY)))
    assert shared.admit(_cmd(2, _intent(2, Side.BUY)))[0]
    shared.mark_sent(2)
    state["position"] = 1
    shared.fill_applied(2, 1)
    shared.terminal(2, 1)
    assert not shared.reserved(2)
    assert shared.admit(_cmd(3, _intent(3, Side.BUY))) == (False, adm.R_PENDING_LIMIT)
    assert shared.admit(_cmd(4, _intent(4, Side.SELL))) == (True, "OK")
    ops = [record["op"] for record in records]
    assert ops.count("admit") == 3
    assert {"reject_unsent", "mark_sent", "settle_external", "terminal", "observe_position"} <= set(ops)


def test_ledger_replay_reproduces_observe_and_settle_records():
    records = []
    shared, state = _admission(limit=2, journal=records.append)
    assert shared.admit(_cmd(1, _intent(1, Side.BUY)))[0]
    state["position"] = 1
    shared.fill_applied(1, 1)
    shared.terminal(1, 1)
    assert shared.admit(_cmd(2, _intent(2, Side.SELL)))[0]
    replayed = PendingExposureLedger.replay(records)
    assert replayed.seq == records[-1]["seq"]
    assert replayed.position("acct", "s", "TXF") == 1
    assert replayed.sums("acct", "s", "TXF", "SELL") == (1, 0)


def test_revalidate_excludes_own_reservation():
    shared, state = _admission(position=0, limit=1)
    cmd = _cmd(1, _intent(1, Side.BUY))
    assert shared.admit(cmd)[0]
    assert shared.revalidate(cmd) == (True, "OK")
    state["halted"] = True
    assert shared.revalidate(cmd) == (False, adm.R_PENDING_LIMIT)
    assert shared.revalidate(_cmd(9, _intent(9, Side.BUY))) == (False, adm.R_UNKNOWN)


def test_reduce_only_revalidation_excludes_own_reservation():
    shared, state = _admission(position=1, limit=1, halted=True)
    cmd = _cmd(1, _intent(1, Side.SELL))
    assert shared.admit(cmd)[0]
    assert shared.revalidate(cmd) == (True, "OK")
    state["position"] = 0
    assert shared.revalidate(cmd) == (False, adm.R_PENDING_LIMIT)


@pytest.mark.parametrize(
    "value,expected", [(None, "enforce"), ("", "enforce"), ("OFF", "off"), (" enforce ", "enforce")]
)
def test_pending_ledger_mode_parses_flag(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("HFT_PENDING_LEDGER", raising=False)
    else:
        monkeypatch.setenv("HFT_PENDING_LEDGER", value)
    assert adm.pending_ledger_mode() == expected


def test_pending_ledger_mode_rejects_unknown_value(monkeypatch):
    monkeypatch.setenv("HFT_PENDING_LEDGER", "shadow")
    with pytest.raises(ValueError):
        adm.pending_ledger_mode()


@pytest.mark.parametrize(
    "settings,env",
    [({"trading_accounts": ["a", "b"]}, ""), ({}, "a,b"), ({"trading_accounts": "a"}, "b")],
)
def test_multiple_trading_accounts_refused(monkeypatch, settings, env):
    monkeypatch.setenv("HFT_TRADING_ACCOUNTS", env)
    with pytest.raises(RuntimeError):
        adm.refuse_multiple_accounts(settings)


def test_single_trading_account_accepted(monkeypatch):
    monkeypatch.setenv("HFT_TRADING_ACCOUNTS", "a, a")
    adm.refuse_multiple_accounts({"trading_accounts": ["a"]})
    assert adm.configured_trading_accounts({"trading_accounts": ["a"]}) == frozenset({"a"})


def _engine(tmp_path, position=0, limit=1, storm_guard=None, rejection_sink=None):
    config = tmp_path / "risk.yaml"
    config.write_text(f"global_defaults:\n  max_position_lots: {limit}\n")
    return RiskEngine(
        str(config),
        asyncio.Queue(),
        asyncio.Queue(),
        position_provider=lambda *_: position,
        storm_guard=storm_guard,
        rejection_sink=rejection_sink,
    )


def test_bootstrap_wiring_off_builds_no_admission(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_PENDING_LEDGER", "off")
    engine = _engine(tmp_path)
    client = MagicMock()
    SystemBootstrapper({})._wire_pending_admission(engine, client)
    assert engine.admission is None
    assert ExposureStore().ttl_release_enabled is True
    client.get_default_account_id.assert_not_called()


def test_bootstrap_wiring_binds_shared_admission_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("HFT_PENDING_LEDGER", raising=False)
    monkeypatch.delenv("HFT_TRADING_ACCOUNTS", raising=False)
    engine = _engine(tmp_path)
    client = MagicMock()
    client.get_default_account_id.return_value = "acct"
    SystemBootstrapper({})._wire_pending_admission(engine, client)
    assert isinstance(engine.admission, adm.SharedAdmission)
    assert ExposureStore().ttl_release_enabled is False


def test_bootstrap_wiring_enforce_refuses_multiple_accounts(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_PENDING_LEDGER", "enforce")
    monkeypatch.setenv("HFT_TRADING_ACCOUNTS", "a,b")
    engine = _engine(tmp_path)
    with pytest.raises(RuntimeError):
        SystemBootstrapper({})._wire_pending_admission(engine, MagicMock())
    assert engine.admission is None


def test_bootstrap_wiring_enforce_refuses_broker_without_account_api(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_PENDING_LEDGER", "enforce")
    monkeypatch.delenv("HFT_TRADING_ACCOUNTS", raising=False)
    engine = _engine(tmp_path)
    with pytest.raises(RuntimeError):
        SystemBootstrapper({})._wire_pending_admission(engine, object())


def _bind(engine, account="acct"):
    return adm.bind_risk_engine(engine, lambda: account)


def test_dlq_replay_keeps_own_reservation_and_releases_on_rejection(tmp_path):
    feedback = asyncio.Queue()
    engine = _engine(tmp_path, limit=1, rejection_sink=feedback)
    shared = _bind(engine)
    cmd = engine.create_command(_intent(1, Side.BUY))
    assert shared.admit(cmd)[0]
    assert engine._revalidate_for_dlq(cmd)
    engine._order_dlq.append((cmd, time.monotonic_ns()))
    engine._drain_order_dlq()
    assert engine.order_queue.get_nowait() is cmd
    assert shared.reserved(cmd.cmd_id)
    stale = engine.create_command(_intent(2, Side.BUY))
    assert shared.admit(stale) == (False, adm.R_PENDING_LIMIT)
    shared.release(cmd)
    assert shared.admit(stale)[0]
    engine._order_dlq.append((stale, time.monotonic_ns() - engine._dlq_ttl_ns - 1))
    engine._drain_order_dlq()
    assert not shared.reserved(stale.cmd_id)
    assert feedback.get_nowait().reason_code == "dlq_ttl_expired"


def test_dlq_revalidation_fails_when_admission_refuses(tmp_path):
    engine = _engine(tmp_path, limit=1)
    shared = _bind(engine, account="")
    cmd = engine.create_command(_intent(1, Side.BUY))
    assert not engine._revalidate_for_dlq(cmd)
    assert len(shared) == 0


async def _run_engine_path(engine, intents):
    for intent in intents:
        engine.intent_queue.put_nowait(intent)
    task = asyncio.create_task(engine.run())
    try:
        await asyncio.wait_for(engine.intent_queue.join(), timeout=5)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    sent = []
    while not engine.order_queue.empty():
        sent.append(engine.order_queue.get_nowait().intent.intent_id)
    return sent


async def _run_gateway_path(engine, storm_guard, intents):
    sent = []

    async def execute(cmd):
        sent.append(cmd.intent.intent_id)
        return True

    adapter = MagicMock(spec=["execute", "running"])
    adapter.execute = AsyncMock(side_effect=execute)
    service = GatewayService(
        channel=LocalIntentChannel(maxsize=64, ttl_ms=0),
        risk_engine=engine,
        order_adapter=adapter,
        exposure_store=ExposureStore(),
        dedup_store=IdempotencyStore(persist_enabled=False),
        storm_guard=storm_guard,
        policy=GatewayPolicy(storm_guard=storm_guard, position_provider=engine._current_strategy_symbol_net_position),
        admission=engine.admission,
    )
    for intent in intents:
        await service._process_envelope(IntentEnvelope(intent, time.monotonic_ns(), intent.idempotency_key))
    return sent


class _Book:
    """The two readings the engine takes from a PositionStore."""

    def __init__(self, positions):
        self.positions_by_key = positions

    def __call__(self, symbol, strategy):
        return self.positions_by_key[(symbol, strategy)]

    def net_qty_for_symbol(self, symbol):
        return sum(qty for (held, _strategy), qty in self.positions_by_key.items() if held == symbol)


def _scenario_engine(tmp_path, name, limits, positions, halted):
    config = tmp_path / f"{name}.yaml"
    lines = ["global_defaults:", "  max_position_lots: 1", "strategies:"]
    lines += [f"  {strategy}:\n    max_position_lots: {limit}" for strategy, limit in limits.items()]
    config.write_text("\n".join(lines) + "\n")
    guard = StormGuard()
    engine = RiskEngine(
        str(config),
        asyncio.Queue(),
        asyncio.Queue(),
        position_provider=_Book(positions),
        storm_guard=guard,
    )
    if halted:
        guard.trigger_halt("scenario")
    _bind(engine)
    return engine, guard


@pytest.mark.asyncio
@pytest.mark.parametrize("halted", [False, True])
async def test_gateway_on_and_off_give_identical_admission_decisions_randomized(tmp_path, monkeypatch, halted):
    monkeypatch.setenv("HFT_PENDING_LEDGER", "enforce")
    rng = random.Random(20261206 + int(halted))
    limits = {}
    positions = {}
    intents = []
    for scenario in range(24):
        strategy = f"s{scenario}"
        symbol = f"SYM{scenario}"
        limits[strategy] = rng.randint(1, 3)
        positions[(symbol, strategy)] = rng.randint(-2, 2)
        for i in range(rng.randint(2, 7)):
            intents.append(
                _intent(
                    scenario * 100 + i + 1,
                    rng.choice((Side.BUY, Side.SELL)),
                    qty=rng.randint(1, 2),
                    strategy=strategy,
                    symbol=symbol,
                )
            )
    rng.shuffle(intents)
    off_engine, _ = _scenario_engine(tmp_path, "off", limits, positions, halted)
    on_engine, on_guard = _scenario_engine(tmp_path, "on", limits, positions, halted)
    off_sent = await _run_engine_path(off_engine, intents)
    on_sent = await _run_gateway_path(on_engine, on_guard, intents)
    assert off_sent == on_sent
    assert 0 < len(off_sent) < len(intents)
    for symbol, strategy in positions:
        assert off_engine.admission.pending_quantities(symbol, strategy) == on_engine.admission.pending_quantities(
            symbol, strategy
        )


@pytest.mark.asyncio
async def test_gateway_admission_refusal_releases_exposure_and_commits_dedup(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_PENDING_LEDGER", "enforce")
    guard = StormGuard()
    engine = _engine(tmp_path, limit=1, storm_guard=guard)
    _bind(engine)
    sent = await _run_gateway_path(engine, guard, [_intent(1, Side.BUY), _intent(2, Side.BUY)])
    assert sent == [1]
    assert engine.admission.pending_quantities("TXF", "s") == (1, 0)


@pytest.mark.parametrize(
    "op", ["observe_position", "admit", "reject_unsent", "mark_sent", "terminal", "settle_external"]
)
def test_journal_gap_blocks_future_exposure_but_not_cancel(op):
    def fail(record):
        if record["op"] == op:
            raise OSError("injected journal failure")

    shared, _ = _admission(limit=5, journal=fail)
    cmd = _cmd(1, _intent(1, Side.BUY))
    if op in ("observe_position", "admit"):
        assert shared.admit(cmd) == (False, adm.R_JOURNAL)
    else:
        assert shared.admit(cmd)[0]
        if op == "reject_unsent":
            shared.release(cmd)
        else:
            shared.mark_sent(1)
            if op == "terminal":
                shared.terminal(1, 0)
            elif op == "settle_external":
                shared.fill_applied(1, 1)
    assert shared.admit(_cmd(2, _intent(2, Side.BUY))) == (False, adm.R_JOURNAL)
    assert shared.admit(_cmd(3, _intent(3, Side.BUY, intent_type=IntentType.CANCEL))) == (True, adm.OK)


@pytest.mark.parametrize(
    "field,value",
    [
        ("qty", 2),
        ("qty", True),
        ("symbol", "other"),
        ("strategy_id", "other"),
        ("side", Side.SELL),
        ("intent_type", IntentType.AMEND),
        ("intent_type", 7),
        ("intent_id", 2),
        ("price", 20000),
    ],
)
def test_revalidate_rejects_changed_command_even_when_object_is_reused(field, value):
    shared, _ = _admission(limit=5)
    cmd = _cmd(1, _intent(1, Side.BUY))
    assert shared.admit(cmd)[0]
    setattr(cmd.intent, field, value)
    assert shared.revalidate(cmd)[0] is False
    assert shared.pending_quantities("TXF", "s") == (1, 0)


def test_enforced_bootstrap_refuses_new_before_journal_start(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_PENDING_LEDGER", "enforce")
    monkeypatch.delenv("HFT_TRADING_ACCOUNTS", raising=False)
    engine = _engine(tmp_path, storm_guard=StormGuard())
    client = MagicMock()
    client.get_default_account_id.return_value = "synthetic"
    SystemBootstrapper({})._wire_pending_admission(engine, client)
    assert engine.admission.admit(_cmd(1, _intent(1, Side.BUY))) == (False, adm.R_JOURNAL)


@pytest.mark.asyncio
async def test_bootstrap_requires_a_single_durable_owner_and_replays_fault_records(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from hft_platform.risk.ledger_journal import JournalFailedError, replay_ledger
    from hft_platform.services.system import _admission_journal

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HFT_PENDING_LEDGER", "enforce")
    monkeypatch.delenv("HFT_TRADING_ACCOUNTS", raising=False)
    engine = _engine(tmp_path, storm_guard=StormGuard())
    SystemBootstrapper({})._wire_pending_admission(engine, SimpleNamespace(get_default_account_id=lambda: "synthetic"))
    shared = engine.admission
    system = SimpleNamespace(
        risk_engine=engine,
        order_adapter=SimpleNamespace(_admission=None),
        exec_service=SimpleNamespace(_admission=shared),
        gateway_service=None,
    )
    with pytest.raises(RuntimeError, match="owner"):
        _admission_journal(system)
    system.order_adapter._admission = shared
    journal = _admission_journal(system)
    await journal.start()
    try:
        bad = _cmd(1, _intent(1, Side.BUY, qty=2**63))
        assert shared.admit(bad) == (False, adm.R_PENDING_FAULT)
        good = _cmd(2, _intent(2, Side.BUY, symbol="other"))
        assert shared.admit(good) == (True, adm.OK)
        assert shared.release(good)
        await journal.confirm()
    finally:
        await asyncio.to_thread(journal.close)
    with pytest.raises(JournalFailedError):
        await journal.start()
    (path,) = (tmp_path / ".state").glob("pending-ledger-*.journal")
    book = replay_ledger(path)
    assert book.frozen("single", "TXF")
    assert book.sums("single", "s", "other", "BUY") == (0, 0)
    assert shared.admit(good) == (False, adm.R_JOURNAL)


def test_explicit_journal_refusal_is_sticky():
    shared, _ = _admission(journal=lambda record: record["op"] != "mark_sent")
    assert shared.admit(_cmd(1, _intent(1, Side.BUY))) == (True, adm.OK)
    assert shared.mark_sent(1) is False
    assert shared.admit(_cmd(2, _intent(2, Side.BUY))) == (False, adm.R_JOURNAL)


@pytest.mark.parametrize("missing", ["risk", "gateway", "execution", "adapter"])
def test_enforced_boot_rejects_an_unbound_participant(monkeypatch, missing):
    from types import SimpleNamespace

    from hft_platform.risk.admission_journal import AdmissionJournal
    from hft_platform.services.system import _admission_journal

    monkeypatch.setenv("HFT_PENDING_LEDGER", "enforce")
    shared, _ = _admission(journal=AdmissionJournal())
    system = SimpleNamespace(
        risk_engine=SimpleNamespace(admission=None if missing == "risk" else shared),
        order_adapter=SimpleNamespace(_admission=None if missing == "adapter" else shared),
        exec_service=SimpleNamespace(_admission=None if missing == "execution" else shared),
        gateway_service=SimpleNamespace(_admission=None if missing == "gateway" else shared),
    )
    with pytest.raises(RuntimeError, match="owner"):
        _admission_journal(system)
    system.risk_engine.admission = shared
    system.order_adapter._admission = shared
    system.exec_service._admission = shared
    system.gateway_service._admission = shared
    assert _admission_journal(system) is shared.durable_journal


def test_missing_engine_controls_never_default_to_allow():
    engine = MagicMock(validators=[])
    with pytest.raises(RuntimeError, match="validator unavailable"):
        adm.engine_limit_provider(engine)("s")
    engine.storm_guard.state = True
    with pytest.raises(RuntimeError, match="unknown StormGuard"):
        adm.engine_reduce_only_provider(engine)("s")
    with pytest.raises(ValueError, match="capacity"):
        adm.SharedAdmission(str, int, int, bool, capacity=0)


@pytest.mark.parametrize(
    "field,value,reason",
    [
        ("position", True, adm.R_POSITION_UNAVAILABLE),
        ("halted", None, adm.R_LIMIT_UNAVAILABLE),
        ("account", "", adm.R_ACCOUNT_UNAVAILABLE),
    ],
)
def test_recheck_provider_failure_preserves_reservation(field, value, reason):
    import numpy as np

    shared, state = _admission(position=np.int64(0))
    cmd = _cmd(1, _intent(1, Side.BUY))
    assert shared.admit(cmd) == (True, adm.OK)
    state[field] = value
    assert shared.revalidate(cmd) == (False, reason)
    assert shared.quantity(1) == 1


def test_admission_capacity_and_invalid_inputs():
    shared, _ = _admission(limit=-1)
    cmd = _cmd(1, _intent(1, Side.BUY))
    assert shared.admit(cmd) == (False, adm.R_LIMIT_UNAVAILABLE)
    shared, _ = _admission(limit=5)
    shared._capacity = 1
    invalid = _cmd(2, _intent(2, Side.BUY, intent_type=True))
    assert shared.admit(invalid) == shared.revalidate(invalid) == (False, adm.R_UNSUPPORTED)
    assert shared.revalidate(_cmd(3, _intent(3, Side.BUY, intent_type=IntentType.CANCEL))) == (True, adm.OK)
    assert shared.admit(_cmd(4, _intent(4, Side.BUY, qty=0))) == (False, adm.R_PENDING_LIMIT)
    assert shared.admit(cmd)[0]
    assert shared.admit(_cmd(5, _intent(5, Side.BUY))) == (False, adm.R_CAPACITY)
    key = shared._by_cmd[1]
    shared._by_cmd[1] = ("different", *key[1:])
    assert shared.revalidate(cmd) == (False, adm.R_ACCOUNT_CHANGED)


@pytest.mark.asyncio
async def test_authorization_rechecks_controls_after_durability():
    journal = MagicMock(spec=adm.AdmissionJournal, ready=True, return_value=True)
    shared, state = _admission(journal=journal)
    cmd = _cmd(1, _intent(1, Side.BUY))
    assert not await shared.authorize_send(cmd, lambda: True)
    assert shared.admit(cmd)[0]
    journal.confirm = AsyncMock(side_effect=lambda: state.update(position=None))
    assert not await shared.authorize_send(cmd, lambda: True)
    journal.confirm.assert_awaited_once()


def test_fault_journal_rejection_latches_revalidation():
    shared, _ = _admission(journal=lambda record: False)
    assert shared._fault_reason(adm.ExposureError("fault", {"seq": 1})) == adm.R_JOURNAL
    assert shared.revalidate(_cmd(1, _intent(1, Side.BUY))) == (False, adm.R_JOURNAL)


def test_missing_index_cannot_release_unrelated_exposure():
    shared, _ = _admission()
    assert shared.admit(_cmd(1, _intent(1, Side.BUY)))[0]
    shared._by_cmd[2] = None
    shared._by_cmd[3] = None
    assert not shared.release_id(2)
    shared.terminal(3, 0)
    assert shared.pending_quantities("TXF", "s") == (1, 0)


def test_optional_halt_observers_and_idempotent_hold_release():
    guard = StormGuard()
    guard.set_state_sink(None)
    guard.release_boot_recovery_hold()
    guard.release_boot_recovery_hold()
    observer = MagicMock(side_effect=RuntimeError)
    guard.add_halt_exempt_sink(observer)
    guard.set_halt_exempt_sink(observer)
    guard._notify_halt_exempt_revoked("s")
    assert observer.call_count == 2


def test_typed_trace_missing_identity_and_malformed_frame():
    engine = MagicMock()
    engine.typed_frame_view.return_value.trace_id = ""
    frame = ("typed_intent_v1", *range(1, 16))
    traced = RiskEngine._trace_typed_command(engine, frame, 1, 2, 3)
    assert isinstance(traced[13], str) and traced[13]
    assert traced[:13] == frame[:13] and traced[14:] == frame[14:]
    assert RiskEngine._trace_typed_command(engine, (), 2, 3, 4) == ()
    assert engine._emit_trace.call_args.args[1].trace_id == "invalid-typed-command:4:2"
