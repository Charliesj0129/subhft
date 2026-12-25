"""Order path guarantees when telemetry, persistence or a queue race fails underneath the adapter."""

from __future__ import annotations

import asyncio
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import structlog

from hft_platform.contracts.strategy import IntentType, OrderCommand, OrderIntent, Side, StormGuardState
from hft_platform.order import adapter as adapter_module
from hft_platform.order.adapter import OrderAdapter
from hft_platform.order.deadletter import DeadLetterQueue, RejectionReason


class _BrokenMetrics:
    """Every metric operation raises, as a half-initialised or collided registry would."""

    def __init__(self) -> None:
        self.attempts: list[str] = []

    def __getattr__(self, name: str) -> "_BrokenMetric":
        return _BrokenMetric(self, name)


class _BrokenMetric:
    def __init__(self, owner: _BrokenMetrics, name: str) -> None:
        self._owner = owner
        self._name = name

    def _fail(self, *_args: object, **_kwargs: object) -> None:
        self._owner.attempts.append(self._name)
        raise RuntimeError("metrics unavailable")

    labels = inc = set = observe = _fail


class _Broker:
    mode = "simulation"
    activate_ca = False

    def __init__(self) -> None:
        self.cancelled: list[object] = []
        self.cancel_result: object = {"ok": True}
        self.cancel_error: Exception | None = None

    def place_order(self, *args: object, **kwargs: object) -> dict[str, str]:
        return {"seq_no": "A1", "ord_no": "B2"}

    def cancel_order(self, trade: object) -> object:
        self.cancelled.append(trade)
        if self.cancel_error is not None:
            raise self.cancel_error
        return self.cancel_result

    def update_order(self, *args: object, **kwargs: object) -> dict[str, str]:
        return {}

    def get_exchange(self, symbol: str) -> str:
        return "TSE"


@pytest.fixture
def config_path(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_ORDER_ID_MAP_PERSIST_PATH", str(tmp_path / "oid_map.jsonl"))
    path = tmp_path / "order.yaml"
    path.write_text(
        "rate_limits:\n  shioaji_soft_cap: 180\n  shioaji_hard_cap: 250\n  window_seconds: 10\n"
        "circuit_breaker:\n  threshold: 5\n  timeout_seconds: 60\n"
    )
    monkeypatch.setattr(adapter_module, "get_dlq", lambda: DeadLetterQueue(str(tmp_path / "dlq")))
    return str(path)


@pytest.fixture
def adapter(config_path):
    built = OrderAdapter(config_path=config_path, order_queue=asyncio.Queue(maxsize=16), broker_client=_Broker())
    built.metrics = _BrokenMetrics()
    yield built
    built.running = False


def _intent(intent_id: int = 1, intent_type: IntentType = IntentType.NEW, **overrides: object) -> OrderIntent:
    fields = dict(
        intent_id=intent_id,
        strategy_id="s1",
        symbol="2330",
        price=1_000_000,
        qty=1,
        side=Side.BUY,
        intent_type=intent_type,
        idempotency_key=f"key-{intent_id}",
    )
    fields.update(overrides)
    return OrderIntent(**fields)


def _command(cmd_id: int = 1, intent_type: IntentType = IntentType.NEW, *, expired: bool = False) -> OrderCommand:
    now = time.monotonic_ns()
    return OrderCommand(
        cmd_id=cmd_id,
        intent=_intent(cmd_id, intent_type),
        deadline_ns=now - 1 if expired else now + 60_000_000_000,
        storm_guard_state=StormGuardState.NORMAL,
        created_ns=now,
    )


def test_a_broken_metrics_registry_and_batch_size_setting_do_not_stop_construction(config_path, monkeypatch):
    broken = _BrokenMetrics()
    real = adapter_module.MetricsRegistry.get()

    class _PartlyBroken:
        def __getattr__(self, name: str) -> object:
            return getattr(broken if name == "order_local_reject_total" else real, name)

    monkeypatch.setattr(adapter_module.MetricsRegistry, "get", staticmethod(_PartlyBroken))
    monkeypatch.setenv("HFT_SHADOW_ORDER_BATCH_SIZE", "many")

    built = OrderAdapter(config_path=config_path, order_queue=asyncio.Queue(), broker_client=_Broker())

    assert broken.attempts == ["order_local_reject_total"]
    assert built.shadow_sink._writer._batch_size == 1


def test_a_failing_recovery_escalation_still_halts_trading(adapter):
    halts: list[str] = []

    def escalate(_reason: str) -> bool:
        raise RuntimeError("coordinator gone")

    adapter._restart_recovery = SimpleNamespace(escalate=escalate)
    adapter._storm_guard = SimpleNamespace(trigger_halt=halts.append)

    adapter._escalate_unknown_hold(7, "s1:7")

    assert halts == ["UNKNOWN_TERMINAL_HOLD: broker order id empty"]


@pytest.mark.parametrize(
    "publish",
    [
        lambda a: a._publish_broker_inflight(),
        lambda a: a._observe_broker_silence_episode(2_000_000_000),
        lambda a: a._count_stale_verify("released"),
        lambda a: a._publish_held_for_verify(),
        lambda a: a._note_late_dispatch(3, _intent(3, IntentType.CANCEL)),
        lambda a: a._count_phantom_bound("lookup_failed"),
    ],
)
def test_metric_publication_failures_never_reach_the_caller(adapter, publish):
    publish(adapter)

    assert len(adapter.metrics.attempts) == 1


def test_a_storm_guard_that_cannot_open_or_close_a_ticket_does_not_block_dispatch(adapter):
    def broken(*_args: object) -> object:
        raise RuntimeError("guard broken")

    adapter._storm_guard = SimpleNamespace(begin_dispatch=broken, end_dispatch=broken)

    assert adapter._begin_dispatch_ticket(_intent()) is None
    asyncio.run(adapter._end_dispatch_ticket(4, _intent(), {"ord_no": "B2"}, 9))
    assert adapter.client.cancelled == []


@pytest.mark.parametrize("cancel_error", [None, ConnectionError("broker away")])
@pytest.mark.asyncio
async def test_an_order_sent_while_halting_is_cancelled_even_without_metrics(adapter, cancel_error):
    trade = SimpleNamespace(order=SimpleNamespace(id="B2"))
    adapter._storm_guard = SimpleNamespace(end_dispatch=lambda _ticket: True)
    adapter.client.cancel_error = cancel_error

    with structlog.testing.capture_logs() as logs:
        await adapter._end_dispatch_ticket(4, _intent(), trade, 9)

    assert adapter.client.cancelled == [trade]
    failed = [entry for entry in logs if entry["event"] == "halt_post_dispatch_defensive_cancel_failed"]
    assert bool(failed) is (cancel_error is not None)


class _Contract:
    def display(self) -> str:
        return "TXFA7"


@pytest.mark.parametrize(
    "contract, symbol, expected",
    [(_Contract(), "TXF", "TXFA7"), (None, "TXFR1", "TXFA6"), (None, "2330", "2330")],
    ids=["resolver", "alias", "raw"],
)
def test_contract_code_is_resolved_without_metrics(adapter, contract, symbol, expected):
    adapter._contract_resolver = SimpleNamespace(snapshot=SimpleNamespace(native_hint=lambda _ref: "hint"))
    adapter._actual_to_config = {"TXFR1": "TXFA6"}
    intent = SimpleNamespace(contract=contract, symbol=symbol)

    assert adapter._resolve_broker_contract_code(intent) == expected
    assert adapter.metrics.attempts == ["order_contract_code_resolution_total"]


@pytest.mark.asyncio
async def test_a_phantom_match_falls_back_to_the_platform_symbol_when_resolution_fails(adapter):
    def fail(_intent_: object) -> str:
        raise LookupError("no contract")

    adapter._resolve_broker_contract_code = fail
    record = SimpleNamespace(intent=_intent())

    assert adapter._match_open_order("s1:1", record, [], set()) is None


@pytest.mark.asyncio
async def test_a_crashing_broker_listing_still_runs_both_settlement_passes(adapter):
    seen: list[tuple[str, object]] = []

    async def listing() -> list[object]:
        raise ConnectionError("broker away")

    async def phantoms(_ttl: float, trades: object) -> None:
        seen.append(("phantoms", trades))

    async def stale(trades: object) -> None:
        seen.append(("stale", trades))
        raise ValueError("bad row")

    adapter._list_open_orders_once = listing
    adapter._settle_expired_phantoms_once = phantoms
    adapter._settle_stale_verify = stale

    with structlog.testing.capture_logs() as logs:
        await adapter._settle_expired_phantoms(300.0)

    assert seen == [("phantoms", None), ("stale", None)]
    assert {"broker_open_order_lookup_crashed", "live_order_stale_verify_crashed"} <= {e["event"] for e in logs}


@pytest.mark.asyncio
async def test_stale_orders_give_their_slots_back_without_metrics(adapter):
    released: list[str] = []
    adapter._send_dispatch_rejection = lambda intent, reason, **_kw: released.append(reason) or True
    old = time.monotonic() - adapter._live_orders_ttl_s - 1
    for key, filled in (("s1:1", 0), ("s1:2", 1)):
        intent = _intent(int(key[-1]))
        adapter.live_orders[key] = {"ord_no": key}
        adapter._live_orders_inserted_at[key] = old
        adapter._track_live_order_intent(key, intent, intent.side)
        if filled:
            adapter._record_fill_ledger(key, filled)

    evicted = await adapter.sweep_stale_live_orders()

    assert evicted == 2
    assert released == ["live_order_ttl_expired"]
    assert adapter.live_orders == {}
    assert {"live_order_swept_after_fill_total", "live_order_ttl_releases_total"} <= set(adapter.metrics.attempts)


@pytest.mark.asyncio
async def test_a_fully_filled_order_is_completed_without_metrics(adapter):
    intent = _intent()
    adapter.live_orders["s1:1"] = {"ord_no": "B2"}
    adapter._track_live_order_intent("s1:1", intent, intent.side)

    assert await adapter.on_order_fill("s1:1", 1) is True
    assert "s1:1" not in adapter.live_orders


def test_a_local_reject_is_booked_when_metrics_and_audit_both_fail(adapter):
    def broken_audit(_row: object) -> None:
        raise OSError("audit disk")

    committed: list[tuple[object, ...]] = []
    adapter._audit_writer = SimpleNamespace(log_risk_decision=broken_audit)
    adapter._dedup_commit = lambda *args: committed.append(args)

    with structlog.testing.capture_logs() as logs:
        adapter._record_local_reject(_intent(), RejectionReason.RATE_LIMIT, "too fast")

    assert committed == [("key-1", False, "too fast", 0)]
    assert any(entry.get("intent_id") == 1 or entry.get("strategy_id") == "s1" for entry in logs)


@pytest.mark.parametrize(
    "answer, label",
    [("timeout", "timeout"), (None, "failed"), (ConnectionError("away"), "error"), ({"ok": True}, "sent")],
)
@pytest.mark.asyncio
async def test_a_cancel_retry_is_audited_with_its_outcome_without_metrics(adapter, answer, label):
    async def call_api(*_args: object, **_kwargs: object) -> object:
        if isinstance(answer, Exception):
            raise answer
        return adapter_module._CANCEL_TIMED_OUT if answer == "timeout" else answer

    rows: list[dict[str, object]] = []
    adapter._call_api = call_api
    adapter._audit_log_order = rows.append
    watch = SimpleNamespace(intent=_intent(2, IntentType.CANCEL), cmd_id=2)

    await adapter._retry_cancel("s1:1", watch, {"ord_no": "B2"})

    assert [row["details"] for row in rows] == [f"result={label}"]


@pytest.mark.asyncio
async def test_an_expired_command_is_rejected_and_never_reaches_the_broker(adapter):
    executed: list[OrderCommand] = []

    async def execute(cmd: OrderCommand) -> bool:
        executed.append(cmd)
        return True

    def broken_flush() -> None:
        raise OSError("disk")

    released: list[str] = []
    adapter.execute = execute
    adapter._dedup_release = released.append
    adapter.shadow_sink = SimpleNamespace(flush=broken_flush)
    await adapter.order_queue.put(_command(5, expired=True))

    with structlog.testing.capture_logs() as logs:
        task = asyncio.create_task(adapter.run())
        async with asyncio.timeout(5):
            while not released:
                await asyncio.sleep(0.01)
        adapter.running = False
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert released == ["key-5"]
    assert executed == []
    assert adapter._api_worker_task is None
    assert any(entry["event"] == "shadow_sink_flush_failed" for entry in logs)


@pytest.mark.asyncio
async def test_drain_reports_a_safety_command_that_cannot_be_dispatched(adapter):
    async def execute(_cmd: OrderCommand) -> bool:
        raise RuntimeError("boom")

    def dispatch(_cmd: OrderCommand) -> object:
        raise RuntimeError("no dispatcher")

    adapter.execute = execute
    adapter._dispatch_to_api = dispatch
    adapter._handle_dispatch_exception = AsyncMock()
    await adapter.order_queue.put(_command(1, IntentType.CANCEL))
    await adapter._api_queue.put(_command(2, IntentType.CANCEL))

    with structlog.testing.capture_logs() as logs:
        await adapter.drain_and_cancel(timeout_s=1.0)
        await asyncio.gather(*adapter._background_tasks)

    events = {entry["event"] for entry in logs}
    assert {"order_drain_safety_cmd_failed", "halt_drain_api_safety_cmd_dispatch_failed"} <= events


class _RacingQueue(asyncio.Queue):
    """Another producer takes the freed slot, ``refusals`` times in a row."""

    refusals = 0

    def put_nowait(self, item: object) -> None:
        if self.refusals:
            self.refusals -= 1
            raise asyncio.QueueFull
        super().put_nowait(item)


@pytest.mark.parametrize("refusals, survivors, rejected", [(2, [1], [2]), (3, [], [1, 2])])
@pytest.mark.asyncio
async def test_an_eviction_race_never_drops_a_command_silently(adapter, refusals, survivors, rejected):
    refused: list[int] = []

    async def reject(intent: OrderIntent, *_args: object) -> None:
        refused.append(intent.intent_id)

    adapter.metrics = MagicMock()
    adapter._api_queue = _RacingQueue(maxsize=1)
    adapter._api_queue.put_nowait(_command(1))
    adapter._api_queue.refusals = refusals
    adapter._reject_before_dispatch = reject
    adapter._resolve_not_sent = lambda cmd, reason: None

    queued = await adapter._enqueue_api(_command(2, IntentType.CANCEL))

    assert queued is False
    assert [cmd.cmd_id for cmd in adapter._api_queue._queue] == survivors
    assert sorted(refused) == rejected


@pytest.mark.asyncio
async def test_a_cancel_evicts_a_new_order_without_metrics(adapter):
    refused: list[int] = []

    async def reject(intent: OrderIntent, *_args: object) -> None:
        refused.append(intent.intent_id)

    adapter._api_queue = asyncio.Queue(maxsize=1)
    adapter._api_queue.put_nowait(_command(1))
    adapter._reject_before_dispatch = reject
    adapter._resolve_not_sent = lambda cmd, reason: None

    assert await adapter._enqueue_api(_command(2, IntentType.CANCEL)) is True
    assert [cmd.cmd_id for cmd in adapter._api_queue._queue] == [2]
    assert refused == [1]


@pytest.mark.parametrize("queue", [SimpleNamespace(), SimpleNamespace(_queue=None)], ids=["no-internals", "empty"])
def test_eviction_gives_up_when_the_queue_cannot_be_inspected(adapter, queue):
    adapter._api_queue = queue

    assert adapter._evict_lower_priority_for_safety_intent(IntentType.CANCEL) is None


def test_shutdown_releases_every_reservation_even_if_one_release_fails(adapter):
    released: list[str] = []
    admission: list[int] = []

    def release(key: str) -> None:
        released.append(key)
        raise RuntimeError("dedup store closed")

    adapter._dedup_release = release
    adapter._admission_release = lambda cmd: admission.append(cmd.cmd_id)
    adapter._api_pending = {"a": _command(1)}
    adapter._api_inflight = [_command(2)]

    adapter._release_pending_on_cancel()

    assert released == ["key-1", "key-2"]
    assert admission == [1, 2]
    assert adapter._api_pending == {} and adapter._api_inflight == []


def test_a_persisted_entry_with_an_unreadable_age_is_not_restored(adapter, tmp_path):
    path = tmp_path / "oid_map.jsonl"
    path.write_text(
        '{"k": "OLD", "v": "s1:1", "t_ns": "yesterday", "s": "live"}\n'
        f'{{"k": "NEW", "v": "s1:2", "t_ns": {time.time_ns()}, "s": "live"}}\n'
    )
    adapter.order_id_map.clear()

    adapter._load_order_id_map()

    assert "NEW" in adapter.order_id_map
    assert "OLD" not in adapter.order_id_map


def test_a_failed_map_publish_survives_a_temp_file_that_cannot_be_removed(adapter, tmp_path, monkeypatch):
    def refuse(*_args: object) -> None:
        raise OSError("read-only")

    adapter.order_id_map["B2"] = "s1:1"
    monkeypatch.setattr(os, "rename", refuse)
    monkeypatch.setattr(os, "unlink", refuse)

    with structlog.testing.capture_logs() as logs:
        adapter.persist_order_id_map()

    assert not (tmp_path / "oid_map.jsonl").exists()
    assert not any(entry["event"] == "order_id_map_persisted" for entry in logs)


def test_releasing_and_recancelling_stale_orders_does_not_depend_on_metrics(adapter):
    released: list[str] = []
    adapter._send_dispatch_rejection = lambda intent, reason, **_kw: released.append(reason) or True
    state = SimpleNamespace(since=time.monotonic() - 10, recancels=1)

    adapter._release_stale("s1:1", _intent(), Side.BUY, verified=False, state=state, now_mono=time.monotonic())

    assert released == ["live_order_ttl_expired"]
    assert "live_order_ttl_releases_total" in adapter.metrics.attempts


@pytest.mark.asyncio
async def test_a_recancel_of_an_order_the_broker_still_lists_is_sent_without_metrics(adapter):
    async def call_api(*_args: object, **_kwargs: object) -> object:
        return {"ok": True}

    adapter._call_api = call_api

    await adapter._recancel_stale("s1:1", {"ord_no": "B2"}, _intent(), 1)

    assert adapter._is_cancel_inflight("s1:1")
    assert "order_actions_total" in adapter.metrics.attempts


@pytest.mark.asyncio
async def test_an_unconfirmed_cancel_is_retried_once_without_metrics(adapter):
    retried: list[str] = []

    async def retry(key: str, _watch: object, _trade: object) -> None:
        retried.append(key)

    adapter._retry_cancel = retry
    adapter.live_orders["s1:1"] = {"ord_no": "B2"}
    adapter._cancel_watch["s1:1"] = adapter_module._CancelWatch(
        time.monotonic() - 3600, _intent(2, IntentType.CANCEL), 2, 0
    )

    assert await adapter.check_unconfirmed_cancels() == 1
    await asyncio.gather(*adapter._cancel_retry_tasks)
    assert retried == ["s1:1"]


def test_an_adapter_without_a_dlq_loop_reports_the_lost_entry(adapter):
    with structlog.testing.capture_logs() as logs:
        adapter._spawn_dlq_add(_intent(), RejectionReason.OUTCOME_UNRESOLVED, "no loop")

    assert [entry["event"] for entry in logs] == ["dlq_add_no_loop"]


def test_a_malformed_legacy_phantom_row_is_skipped_and_the_rest_are_kept(adapter):
    adapter._get_phantom_legacy_keys().update({"s1:1": ("only-one",), "s1:2": (1, "2330")})
    adapter._get_phantom_legacy_intents()["s1:2"] = _intent(2)

    adapter._phantom_materialize_legacy()

    assert list(adapter._get_phantom_records()) == ["s1:2"]
    assert adapter._take_phantom_record("s1:2") is True


@pytest.mark.parametrize("failure", [None, ConnectionError("away")])
def test_a_broker_answer_arriving_after_the_loop_closed_is_discarded_quietly(adapter, failure):
    jobs: list[tuple[object, object]] = []
    adapter._broker_pool = SimpleNamespace(submit=lambda work, refused, safety: jobs.append((work, refused)))

    def call() -> str:
        if failure is not None:
            raise failure
        return "late"

    async def start() -> None:
        task = asyncio.create_task(adapter._run_blocking_call(call))
        while not jobs:
            await asyncio.sleep(0)
        task.cancel()

    asyncio.run(start())
    work, refused = jobs[0]

    assert work() is None
    assert refused(ConnectionError("pool closed")) is None


def test_a_pool_that_cannot_prestart_is_reported_and_tolerated(adapter):
    def refuse() -> None:
        raise adapter_module.BrokerPoolRefused("closed", "closed")

    adapter._broker_pool = SimpleNamespace(prestart=refuse)

    with structlog.testing.capture_logs() as logs:
        adapter._prestart_broker_pool()

    assert [entry["event"] for entry in logs] == ["broker_worker_prestart_failed"]


def test_a_refused_broker_call_answers_like_a_guard_timeout_without_metrics(adapter):
    refusal = adapter_module.BrokerPoolRefused("saturated", "saturated")

    answer = adapter._refuse_broker_call("cancel_order", _intent(), refusal)

    assert answer is adapter_module._GUARD_TIMEOUT
    assert adapter.metrics.attempts == ["order_local_reject_total"]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["halted", "backpressure", "expired", "sent", "crashed"])
async def test_the_api_worker_survives_an_item_that_left_the_inflight_list(adapter, path):
    outcomes: list[str] = []
    processed = asyncio.Event()

    def note(name: str) -> None:
        adapter._api_inflight.clear()
        outcomes.append(name)
        processed.set()

    async def reject(*_args: object, **_kwargs: object) -> None:
        note("backpressure")

    async def dlq(_intent_: object, reason: RejectionReason, *_args: object, **_kwargs: object) -> None:
        note(reason.value)

    async def dispatch(_cmd: OrderCommand) -> bool:
        if path == "crashed":
            raise ConnectionError("away")
        note("sent")
        return True

    async def handle(**_kwargs: object) -> None:
        note("crashed")

    adapter.metrics = MagicMock()
    adapter._api_coalesce_window_s = 0
    adapter._add_to_dlq = dlq
    adapter._reject_before_dispatch = reject
    adapter._dispatch_to_api = dispatch
    adapter._handle_dispatch_exception = handle
    adapter._backpressure_blocks = lambda _intent_: path == "backpressure"
    if path == "halted":
        adapter._storm_guard = SimpleNamespace(state=StormGuardState.HALT)
    adapter.running = True
    worker = asyncio.create_task(adapter._api_worker())
    await adapter._api_queue.put(_command(1, expired=path == "expired"))

    async with asyncio.timeout(5):
        await processed.wait()
    await asyncio.sleep(0)

    assert not worker.done()
    assert len(outcomes) == 1
    worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker
