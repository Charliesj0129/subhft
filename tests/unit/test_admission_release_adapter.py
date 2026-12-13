"""OrderAdapter marks an order sent right before the broker call and releases it exactly once when it never left.

Every scenario ends with the pending quantity at zero and exactly one retirement of the reservation,
or, where the order may exist at the broker, with the reservation kept.
"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderCommand, OrderIntent, Side, StormGuardState
from hft_platform.execution.router import ExecutionRouter
from hft_platform.order.adapter import OrderAdapter
from hft_platform.order.dispatch_outcome import DispatchOutcome
from hft_platform.risk import admission as adm

SYMBOL = "TMFK6"
STRATEGY = "R47_MAKER_TMF"


@pytest.fixture()
def tmp_config(tmp_path):
    cfg = tmp_path / "order.yaml"
    cfg.write_text(
        "rate_limits:\n"
        "  shioaji_soft_cap: 180\n"
        "  shioaji_hard_cap: 250\n"
        "  window_seconds: 10\n"
        "circuit_breaker:\n"
        "  threshold: 5\n"
        "  timeout_seconds: 60\n"
    )
    return str(cfg)


@pytest.fixture(autouse=True)
def _mock_infra():
    with (
        patch("hft_platform.order.adapter.MetricsRegistry") as mm,
        patch("hft_platform.order.adapter.LatencyRecorder") as ml,
        patch("hft_platform.order.adapter.SymbolMetadata"),
        patch("hft_platform.order.adapter.PriceCodec"),
        patch("hft_platform.order.adapter.SymbolMetadataPriceScaleProvider"),
        patch("hft_platform.order.adapter.get_dlq") as md,
    ):
        mm.get.return_value = MagicMock()
        ml.get.return_value = MagicMock()
        md.return_value = MagicMock()
        yield


class _Harness:
    def __init__(self, tmp_config: str, place_order: Any = None, enforce: bool = True) -> None:
        self.events: list[str] = []
        self.records: list[dict[str, Any]] = []
        self.placed = 0

        def default_place_order(**kwargs: Any) -> Any:
            self.events.append("place_order")
            self.placed += 1
            return SimpleNamespace(order=SimpleNamespace(id="X1", seqno="1", ordno="O1"), status=None)

        client = MagicMock()
        client.get_exchange = MagicMock(return_value="TAIFEX")
        client.place_order = place_order if place_order is not None else default_place_order
        client.mode = "simulation"
        client.activate_ca = False
        self.adapter = OrderAdapter(
            config_path=tmp_config, order_queue=asyncio.Queue(maxsize=128), broker_client=client
        )
        codec = MagicMock()
        codec.encode_side.return_value = "Buy"
        codec.encode_tif.return_value = "ROD"
        codec.encode_price_type.return_value = "LMT"
        self.adapter._broker_codec = codec
        self.adapter._add_to_dlq = AsyncMock()
        self.adapter.set_rejection_sink(asyncio.Queue(maxsize=64))

        def sink(record: dict[str, Any]) -> None:
            self.records.append(record)
            self.events.append(record["op"])

        self.shared = adm.SharedAdmission(
            account_provider=lambda: "acct",
            position_provider=lambda symbol, strategy: 0,
            limit_provider=lambda strategy: 5,
            reduce_only_provider=lambda strategy: False,
            journal=sink,
        )
        if enforce:
            self.adapter.set_admission(self.shared)

    def admit(self, intent_id: int = 1, qty: int = 1) -> OrderCommand:
        intent = OrderIntent(
            intent_id=intent_id,
            strategy_id=STRATEGY,
            symbol=SYMBOL,
            price=4623_9000,
            qty=qty,
            side=Side.BUY,
            intent_type=IntentType.NEW,
            tif=TIF.LIMIT,
            idempotency_key=f"k{intent_id}",
        )
        cmd = OrderCommand(
            cmd_id=100 + intent_id, intent=intent, deadline_ns=0, storm_guard_state=StormGuardState.NORMAL
        )
        assert self.shared.admit(cmd) == (True, "OK")
        return cmd

    def pending(self) -> tuple[int, int]:
        return self.shared.pending_quantities(SYMBOL, STRATEGY)

    def count(self, op: str) -> int:
        return [record["op"] for record in self.records].count(op)


@pytest.mark.asyncio
async def test_mark_sent_precedes_the_broker_call_and_the_reservation_stays_after_a_send(tmp_config):
    h = _Harness(tmp_config)
    cmd = h.admit()
    h.events.clear()
    assert await h.adapter._dispatch_to_api(cmd) is True
    assert h.events == ["mark_sent", "place_order"]
    assert h.pending() == (1, 0)
    assert h.shared.reserved(cmd.cmd_id)
    assert h.count("reject_unsent") == 0
    assert h.adapter._admission_release(cmd) is None
    assert h.shared.reserved(cmd.cmd_id)


@pytest.mark.asyncio
async def test_broker_reject_before_send_without_a_codec_releases_pending_once(tmp_config):
    h = _Harness(tmp_config)
    h.adapter._broker_codec = None
    cmd = h.admit()
    assert await h.adapter.execute(cmd) is False
    assert h.pending() == (0, 0)
    assert h.count("reject_unsent") == 1
    assert h.count("mark_sent") == 0
    assert h.placed == 0
    assert h.shared.release(cmd) is False
    assert h.count("reject_unsent") == 1


@pytest.mark.asyncio
async def test_api_guard_timeout_before_send_releases_pending_once(tmp_config):
    h = _Harness(tmp_config)
    h.adapter._api_semaphore = asyncio.Semaphore(0)
    h.adapter._api_guard_timeout_s = 0.001
    cmd = h.admit()
    assert await h.adapter.execute(cmd) is False
    assert h.placed == 0
    assert h.count("mark_sent") == 0
    assert h.pending() == (0, 0)
    assert h.count("reject_unsent") == 1
    assert len(h.shared) == 0


@pytest.mark.asyncio
async def test_timeout_after_send_keeps_the_reservation_until_the_sdk_answers_no_order(tmp_config):
    release = threading.Event()

    def hang(**kwargs: Any) -> None:
        release.wait(timeout=5.0)

    h = _Harness(tmp_config, place_order=hang)
    h.adapter._api_timeout_s = 0.05
    cmd = h.admit()
    try:
        assert await h.adapter.execute(cmd) is False
    finally:
        release.set()
    assert h.count("mark_sent") == 1
    assert h.pending() == (1, 0)
    assert h.shared.reserved(cmd.cmd_id)
    assert h.count("reject_unsent") == 0
    assert h.count("terminal") == 0
    h.adapter._release_unsent_phantom(cmd.intent)
    assert h.pending() == (0, 0)
    assert h.count("terminal") == 1
    h.adapter._release_unsent_phantom(cmd.intent)
    assert h.count("terminal") == 1


@pytest.mark.asyncio
async def test_broker_error_with_no_order_retires_the_reservation_once(tmp_config):
    def refuse(**kwargs: Any) -> None:
        raise ValueError("contract not tradable")

    h = _Harness(tmp_config, place_order=refuse)
    cmd = h.admit()
    assert await h.adapter.execute(cmd) is False
    assert h.count("mark_sent") == 1
    assert h.pending() == (0, 0)
    assert h.count("terminal") == 1
    assert h.count("reject_unsent") == 0
    assert len(h.shared) == 0
    assert h.shared.release(cmd) is False
    assert h.count("terminal") == 1


@pytest.mark.asyncio
async def test_local_refusal_before_dispatch_releases_pending_once_even_if_the_gateway_releases_too(tmp_config):
    h = _Harness(tmp_config)
    h.adapter.circuit_breaker.is_open = MagicMock(return_value=True)
    cmd = h.admit()
    assert await h.adapter.execute_with_outcome(cmd) is DispatchOutcome.NOT_SENT
    assert h.pending() == (0, 0)
    assert h.count("reject_unsent") == 1
    assert h.shared.release(cmd) is False
    assert h.count("reject_unsent") == 1


@pytest.mark.asyncio
async def test_a_gate_exception_releases_the_unsent_reservation_and_propagates(tmp_config):
    h = _Harness(tmp_config)
    h.adapter._order_mode_refusal = MagicMock(side_effect=RuntimeError("boom"))
    cmd = h.admit()
    with pytest.raises(RuntimeError):
        await h.adapter.execute_with_outcome(cmd)
    assert h.pending() == (0, 0)
    assert h.count("reject_unsent") == 1


@pytest.mark.asyncio
async def test_a_queued_command_keeps_its_reservation_until_the_worker_decides(tmp_config):
    h = _Harness(tmp_config)
    h.adapter.running = True
    cmd = h.admit()
    assert await h.adapter.execute_with_outcome(cmd) is True
    assert h.pending() == (1, 0)
    assert h.shared.reserved(cmd.cmd_id)
    assert h.count("reject_unsent") == 0


@pytest.mark.asyncio
async def test_queue_full_refusal_releases_pending_once(tmp_config):
    h = _Harness(tmp_config)
    h.adapter.running = True
    h.adapter._api_queue = asyncio.Queue(maxsize=1)
    h.adapter._api_queue.put_nowait(object())
    cmd = h.admit()
    assert await h.adapter.execute_with_outcome(cmd) is DispatchOutcome.NOT_SENT
    assert h.pending() == (0, 0)
    assert h.count("reject_unsent") == 1


@pytest.mark.asyncio
async def test_worker_halt_skip_releases_pending_once(tmp_config):
    h = _Harness(tmp_config)
    guard = SimpleNamespace(state=StormGuardState.NORMAL, is_halt_exempt=lambda strategy_id: False)
    h.adapter._storm_guard = guard
    h.adapter.running = True
    released = asyncio.Event()
    loop = asyncio.get_running_loop()
    original = h.shared._journal

    def sink(record: dict[str, Any]) -> None:
        original(record)
        if record["op"] == "reject_unsent":
            loop.call_soon_threadsafe(released.set)

    h.shared._journal = sink
    cmd = h.admit()
    assert await h.adapter.execute_with_outcome(cmd) is True
    guard.state = StormGuardState.HALT
    worker = asyncio.create_task(h.adapter._api_worker())
    try:
        await asyncio.wait_for(released.wait(), timeout=2.0)
    finally:
        h.adapter.running = False
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker
    assert h.pending() == (0, 0)
    assert h.count("reject_unsent") == 1
    assert h.placed == 0


@pytest.mark.asyncio
async def test_a_coalesced_or_evicted_command_releases_pending_once(tmp_config):
    h = _Harness(tmp_config)
    cmd = h.admit()
    h.adapter._resolve_not_sent(cmd, "COALESCED")
    h.adapter._resolve_not_sent(cmd, "COALESCED")
    assert h.pending() == (0, 0)
    assert h.count("reject_unsent") == 1


@pytest.mark.asyncio
async def test_cancel_cleanup_releases_unsent_commands_and_keeps_sent_ones(tmp_config):
    h = _Harness(tmp_config)
    unsent = h.admit(1)
    sent = h.admit(2)
    h.shared.mark_sent(sent.cmd_id)
    h.adapter._api_pending[("new", STRATEGY, SYMBOL, 1)] = unsent
    h.adapter._api_inflight = [sent]
    h.adapter._release_pending_on_cancel()
    assert h.count("reject_unsent") == 1
    assert not h.shared.reserved(unsent.cmd_id)
    assert h.shared.reserved(sent.cmd_id)
    assert h.pending() == (1, 0)


@pytest.mark.asyncio
async def test_stale_order_verified_gone_retires_the_reservation_once_and_unverified_keeps_it(tmp_config):
    h = _Harness(tmp_config)
    cmd = h.admit()
    h.shared.mark_sent(cmd.cmd_id)
    key = f"{STRATEGY}:{cmd.intent.intent_id}"
    state = SimpleNamespace(since=0.0, recancels=0)
    h.adapter._release_stale(key, cmd.intent, Side.BUY, verified=False, state=state, now_mono=1.0)
    assert h.pending() == (1, 0)
    assert h.count("terminal") == 0
    h.adapter._release_stale(key, cmd.intent, Side.BUY, verified=True, state=state, now_mono=1.0)
    h.adapter._release_stale(key, cmd.intent, Side.BUY, verified=True, state=state, now_mono=1.0)
    assert h.pending() == (0, 0)
    assert h.count("terminal") == 1


@pytest.mark.asyncio
async def test_off_mode_passes_no_send_hook_and_changes_no_outcome(tmp_config):
    h = _Harness(tmp_config, enforce=False)
    assert h.adapter._admission is None
    seen: list[dict[str, Any]] = []
    real_call_api = h.adapter._call_api

    async def spy(op: str, fn: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs)
        return await real_call_api(op, fn, *args, **kwargs)

    cmd = h.admit()
    with patch.object(h.adapter, "_call_api", spy):
        assert await h.adapter.execute_with_outcome(cmd) is True
    assert seen and all("before_send" not in kwargs for kwargs in seen)
    assert h.count("mark_sent") == 0
    assert h.pending() == (1, 0)
    h.adapter._admission_release(cmd)
    h.adapter._admission_broker_refused(cmd)
    h.adapter._admission_terminal_for_key(f"{STRATEGY}:{cmd.intent.intent_id}")
    assert h.pending() == (1, 0)


@pytest.mark.asyncio
async def test_off_mode_refusal_leaves_a_foreign_reservation_alone(tmp_config):
    h = _Harness(tmp_config, enforce=False)
    h.adapter.circuit_breaker.is_open = MagicMock(return_value=True)
    cmd = h.admit()
    assert await h.adapter.execute_with_outcome(cmd) is DispatchOutcome.NOT_SENT
    assert h.shared.reserved(cmd.cmd_id)
    assert h.count("reject_unsent") == 0


@pytest.mark.asyncio
async def test_enforce_passes_the_send_hook_to_the_broker_call_only_for_a_new_order(tmp_config):
    h = _Harness(tmp_config)
    seen: list[dict[str, Any]] = []
    real_call_api = h.adapter._call_api

    async def spy(op: str, fn: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append({"op": op, **kwargs})
        return await real_call_api(op, fn, *args, **kwargs)

    cmd = h.admit()
    with patch.object(h.adapter, "_call_api", spy):
        assert await h.adapter._dispatch_to_api(cmd) is True
    assert [entry["op"] for entry in seen] == ["place_order"]
    assert callable(seen[0]["before_send"])


@pytest.mark.asyncio
async def test_router_binding_in_bootstrap_order_hands_the_adapter_the_risk_engine_admission(tmp_config):
    h = _Harness(tmp_config, enforce=False)
    assert h.adapter._admission is None
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {}, MagicMock(), MagicMock())
    router.set_risk_engine(SimpleNamespace(admission=h.shared))
    router.set_fill_tracker(h.adapter)
    assert h.adapter._admission is h.shared
    cmd = h.admit()
    assert await h.adapter._dispatch_to_api(cmd) is True
    assert h.count("mark_sent") == 1


@pytest.mark.asyncio
async def test_router_binding_without_an_admission_leaves_the_adapter_unbound(tmp_config):
    h = _Harness(tmp_config, enforce=False)
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {}, MagicMock(), MagicMock())
    router.set_risk_engine(SimpleNamespace(admission=None))
    router.set_fill_tracker(h.adapter)
    assert h.adapter._admission is None


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["released", "mark_failed", "mark_missing", "replay", "changed", "expired"])
async def test_new_requires_one_confirmed_matching_reservation_at_sdk_entry(tmp_config, fault, monkeypatch):
    from hft_platform.risk.pending_exposure import PendingExposureLedger

    h = _Harness(tmp_config)
    cmd = h.admit()
    if fault == "released":
        assert h.shared.release(cmd)
    elif fault == "mark_failed":

        def fail(record):
            raise OSError("disk full")

        h.shared._journal = fail
    elif fault == "mark_missing":
        monkeypatch.setattr(PendingExposureLedger, "mark_sent", lambda self, key: None)
    elif fault == "replay":
        h.shared.mark_sent(cmd.cmd_id)
    elif fault == "expired":
        cmd.deadline_ns = 1
    else:
        cmd.intent.qty += 1
    sent = await h.adapter._dispatch_to_api(cmd)
    assert h.placed == 0
    assert sent is False
    assert not h.adapter.live_orders
    assert not h.adapter._pending_order_keys
    if fault == "replay":
        assert h.shared.reserved(cmd.cmd_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    ["none", "halt", "unknown", "account", "position", "side", "expired", "disabled", "cancelled", "invalid_type"],
)
async def test_durable_new_rechecks_authority_after_fsync(tmp_config, tmp_path, monkeypatch, change):
    from hft_platform.risk import ledger_journal
    from hft_platform.risk.admission_journal import AdmissionJournal

    h = _Harness(tmp_config)
    journal = AdmissionJournal(tmp_path)
    h.shared._journal = journal
    h.shared._account_provider = lambda: "private-test-label"
    await journal.start()
    entered = asyncio.Event()
    resume = asyncio.Event()
    confirm = AdmissionJournal.confirm

    async def pause(self):
        entered.set()
        await resume.wait()
        await confirm(self)

    monkeypatch.setattr(AdmissionJournal, "confirm", pause)
    cmd = h.admit()
    task = asyncio.create_task(h.adapter._dispatch_to_api(cmd))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert h.placed == 0
        if change == "halt":
            h.adapter._storm_guard = SimpleNamespace(state=StormGuardState.HALT, is_halt_exempt=lambda _: False)
        elif change == "unknown":
            h.adapter._storm_guard = SimpleNamespace(state=None)
        elif change == "account":
            h.shared._account_provider = lambda: "changed"
        elif change == "position":
            h.shared._position_provider = lambda *_: 5
        elif change == "side":
            cmd.intent.side = Side.SELL
        elif change == "expired":
            cmd.deadline_ns = 1
        elif change == "disabled":
            h.adapter._order_mode = "disabled"
        elif change == "invalid_type":
            cmd.intent.intent_type = False
        if change == "cancelled":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not h.adapter._pending_order_keys
        else:
            resume.set()
            assert await task is (change == "none")
        assert h.placed == int(change == "none")
        if change == "none":
            assert h.pending() == (1, 0)
            h.shared.fill_applied(cmd.cmd_id, 1)
        else:
            assert not h.adapter.live_orders
        assert h.pending() == (0, 0)
    finally:
        resume.set()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.to_thread(journal.close)
    (path,) = tmp_path.glob("pending-ledger-*.journal")
    assert b"private-test-label" not in path.read_bytes()
    assert path.stat().st_mode & 0o077 == 0
    records = ledger_journal.read_journal(path).records
    assert [record["op"] for record in records[:3]] == ["observe_position", "admit", "mark_sent"]
    assert records[-1]["op"] == ("terminal" if change == "none" else "abort_uncalled")
    replayed = ledger_journal.replay_ledger(path)
    assert replayed.sums("single", STRATEGY, SYMBOL, "BUY") == (0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["no_progress", "fsync", "unexpected"])
async def test_failed_writer_prevents_sdk_entry_and_keeps_cancel_available(tmp_config, tmp_path, monkeypatch, failure):
    from hft_platform.risk import ledger_journal as lj
    from hft_platform.risk.admission_journal import AdmissionJournal

    h = _Harness(tmp_config)
    journal = AdmissionJournal(tmp_path)
    h.shared._journal = journal
    await journal.start()
    try:
        cmd = h.admit()
        await journal.confirm()

        def fail_sync(_fd):
            if failure == "fsync":
                raise OSError("injected fsync failure")
            raise RuntimeError("unexpected writer failure")

        if failure == "no_progress":
            monkeypatch.setattr(lj, "_write", lambda *_: 0)
        else:
            monkeypatch.setattr(lj, "_fdatasync", fail_sync)
        assert await h.adapter._dispatch_to_api(cmd) is False
        assert h.placed == 0
        assert not journal.ready
        assert h.shared.admit(cmd) == (False, adm.R_JOURNAL)
        cmd.intent.intent_type = IntentType.CANCEL
        assert h.shared.admit(cmd) == (True, adm.OK)
        assert await h.adapter._call_api("cancel_order", lambda: "cancelled", intent=cmd.intent) == "cancelled"
    finally:
        with pytest.raises(lj.JournalFailedError, match="incomplete"):
            await asyncio.to_thread(journal.close)
