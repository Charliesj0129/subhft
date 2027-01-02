import asyncio
import collections
import gc
import os
import threading
import time
from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Any, Dict, Optional

from structlog import get_logger

from hft_platform.contracts.strategy import (
    IntentType,
    OrderCommand,
    RiskFeedback,
    Side,
    typed_intent_id,
    typed_intent_side,
    typed_intent_strategy_id,
    typed_intent_symbol,
    typed_intent_type,
)
from hft_platform.core import timebase
from hft_platform.core.pricing import PriceCodec
from hft_platform.core.session_hooks import SessionHookManager
from hft_platform.observability.health import HealthServer
from hft_platform.observability.metrics import MetricsRegistry
from hft_platform.ops import quarantine_requests, rearm_requests
from hft_platform.ops.evidence import get_shared_autonomy_evidence_writer
from hft_platform.ops.flatten_gate import FlattenGate, FlattenStatus
from hft_platform.ops.manual_rearm import ManualRearmGate
from hft_platform.ops.platform_degrade import get_shared_platform_degrade_controller
from hft_platform.order.broker_worker import DEFAULT_CLOSE_TIMEOUT_NS
from hft_platform.risk import daily_loss_state, halt_causes, kill_switch, manual_latches
from hft_platform.risk.admission import MODE_ENFORCE, SharedAdmission, pending_ledger_mode
from hft_platform.risk.admission_journal import AdmissionJournal
from hft_platform.risk.expiry import DEFAULT_EXPIRY_CUTOFF_MINUTE
from hft_platform.risk.loss_exit import TRIGGER_KILL_SWITCH, LossExitController, OpenPosition, is_platform_exit
from hft_platform.risk.storm_guard import StormGuardState
from hft_platform.risk.validators import DailyLossLimitValidator, ExpiringContractValidator
from hft_platform.services.bootstrap import SystemBootstrapper, resolve_order_mode
from hft_platform.services.heartbeat import DEFAULT_HEARTBEAT_PATH, heartbeat_writable, write_heartbeat
from hft_platform.services.loop_watchdog import LoopStallWatchdog
from hft_platform.utils import jsonfast
from hft_platform.utils.logging import configure_logging

logger = get_logger("system")

_BROKER_POOL_CLOSE_TIMEOUT_NS = DEFAULT_CLOSE_TIMEOUT_NS
"""How long shutdown lets the broker call pool finish the calls it admitted (in the SDK or queued behind one)
before it rejects the unstarted rest with an outcome; the same bound the pool's own default carries."""

_BROKER_POOL_SETTLE_TIMEOUT_S = 5.0
"""How long shutdown waits for the adapter's detached safety dispatches (the CANCEL and FORCE_FLAT commands
`drain_and_cancel` hands to background tasks) to reach the pool before the pool stops taking calls."""

# Where the recorder bridge starts reading the bus: before the first event, to capture all of them. The bus is
# told the same position at startup (reserve_consumer) so the consumed-slot release cannot pass it first.
_RECORDER_BRIDGE_START_CURSOR = -1


def _payload_field(payload: Any, key: str) -> Any:
    """Read a field from a broker payload that may be a dict or an object.

    shioaji 1.5.x hands the order topic a Rust-backed mapping while other
    callbacks arrive as plain objects, so every payload read has to work both
    ways.
    """
    if payload is None:
        return None
    if isinstance(payload, dict):
        return payload.get(key)
    return getattr(payload, key, None)


def _read_kill_switch_reason(path: str) -> str:
    """Read kill-switch reason from JSON file. Runs in executor thread."""
    return kill_switch.read_reason(path)


# Writers of the kill switch whose switch may close the book: a person, by
# ``hft risk halt`` or Telegram ``/stop``. The startup recovery gate writes it
# because the position truth is unknown, and a closing order computed from an
# unknown book can open a position; an unreadable or actor-less record is
# treated the same way.
_KILL_FLATTEN_ACTORS = frozenset({"cli", "telegram"})


def _read_kill_switch_actor(path: str) -> str:
    """Actor recorded in the kill-switch file, ``"unreadable"`` when it cannot be read. Runs in an executor."""
    try:
        return str(kill_switch.read_payload(path).get("actor", ""))
    except (OSError, ValueError, AttributeError):
        return "unreadable"


def _log_safety_dispatch_error(task: "asyncio.Task[None]") -> None:
    """done_callback for safety-order dispatch tasks during HALT drain."""
    exc = task.exception() if not task.cancelled() else None
    if exc is not None:
        logger.critical("halt_drain_safety_cmd_execute_failed", error=str(exc))


def _audit_persistence_writer_for_recorder(recorder: Any) -> Any | None:
    """Return the correct AuditWriter sink for the recorder's active mode."""
    mode = getattr(getattr(recorder, "_mode", ""), "value", getattr(recorder, "_mode", ""))
    if mode == "wal_first":
        queue = getattr(recorder, "queue", None)
        if queue is None:
            logger.warning(
                "audit_writer_wal_first_queue_unavailable",
                message="Audit rows will use structlog fallback; recorder queue is unavailable.",
            )
            return None
        from hft_platform.recorder.audit import RecorderQueueAuditWriter

        return RecorderQueueAuditWriter(queue)
    return getattr(recorder, "writer", None)


#: Distinguishes "caller did not supply state" from "the shared read failed and
#: returned None". Without it the failure path read runtime_state.json twice and
#: logged two warnings on every one-second supervisor tick.
_STATE_NOT_SUPPLIED: Any = object()

#: Supervisor ticks between "still unpriceable" reminders. The supervisor runs
#: at 1 Hz, so 3600 is hourly: 24 lines a day instead of 86,400.
DEFAULT_MTM_INCOMPLETE_REPEAT_TICKS = 3600


def _admission_journal(system: "HFTSystem") -> AdmissionJournal | None:
    owner = getattr(system.risk_engine, "admission", None)
    participants: tuple[object, ...] = (system.order_adapter, system.exec_service)
    if system.gateway_service is not None:
        participants += (system.gateway_service,)
    if not isinstance(owner, SharedAdmission):
        if pending_ledger_mode() == MODE_ENFORCE or any(
            isinstance(getattr(service, "_admission", None), SharedAdmission) for service in participants
        ):
            raise RuntimeError("pending admission missing risk owner")
        return None
    journal = owner.durable_journal
    if journal is None or any(getattr(service, "_admission", None) is not owner for service in participants):
        raise RuntimeError("pending admission requires one journalled owner across risk, gateway, order and execution")
    return journal


async def _boot_order_token_epoch(order_adapter: Any) -> bool:
    """Persist the broker order-token epoch before the order path starts.

    The adapter increments and fsyncs the epoch once; every token of this process is built
    on it, so a token cannot repeat one an earlier process sent. When the epoch cannot be
    persisted the adapter refuses NEW and FORCE_FLAT orders and keeps CANCEL and AMEND
    open; this logs that state once at startup. A restart retries.
    """
    boot = getattr(order_adapter, "boot_order_token_epoch", None)
    if not callable(boot):
        return True
    ready = await asyncio.to_thread(boot)
    if ready is False:
        logger.critical(
            "order_token_epoch_unavailable",
            detail="order tokens are refused until a restart persists a new epoch",
        )
        return False
    return True


def _mtm_repeat_ticks_from_env() -> int:
    """Read ``HFT_MTM_INCOMPLETE_REPEAT_TICKS``; ``<= 0`` means edges only.

    Read once at construction rather than per tick, matching how the other
    supervisor intervals are resolved.
    """
    raw = os.getenv("HFT_MTM_INCOMPLETE_REPEAT_TICKS", "").strip()
    if not raw:
        return DEFAULT_MTM_INCOMPLETE_REPEAT_TICKS
    try:
        value = int(raw)
    except ValueError:
        logger.warning(
            "mtm_repeat_ticks_invalid",
            value=raw,
            using=DEFAULT_MTM_INCOMPLETE_REPEAT_TICKS,
        )
        return DEFAULT_MTM_INCOMPLETE_REPEAT_TICKS
    return max(0, value)


def _reduced_on_the_same_side(initial: int, remaining: int) -> bool:
    """A partial flatten: smaller and still on the same side. A position that crossed over was not flattened."""
    return abs(remaining) < abs(initial) and (remaining > 0) == (initial > 0)


def _start_fault_detector(system: Any) -> None:
    """Start the observe-only critical fault detector; a failure here never stops the engine."""
    system._fault_detector = None
    try:
        from hft_platform.observability.fault_detector import build_fault_detector

        detector = build_fault_detector(system, asyncio.get_running_loop())
        if detector is not None:
            detector.start()
            system._fault_detector = detector
    except Exception as exc:
        logger.error("critical_fault_detector_unavailable", error_type=type(exc).__name__, error=str(exc))


def _stop_fault_detector(system: Any) -> None:
    detector = getattr(system, "_fault_detector", None)
    if detector is not None:
        detector.stop()


def _bind_hotpath_recovery(system: Any) -> None:
    """Couple an enforcing hot path to automatic recovery; a shadow hot path is a pure observer and is never bound."""
    from hft_platform.hotpath.assembly import MODE_ENFORCE

    hotpath = getattr(system, "hotpath_assembly", None)
    if hotpath is None or getattr(hotpath, "mode", None) != MODE_ENFORCE:
        return
    system.auto_recovery._hotpath = hotpath
    hotpath.bind_recovery(system.auto_recovery)


def _proven_repair(system: Any) -> Any:
    """The deal-evidence repair for boot recovery, or None when a part it needs is not there."""
    from hft_platform.execution.proven_repair import ProvenRepair

    client = getattr(system, "order_client", None)
    router = getattr(system, "exec_service", None)
    account = getattr(client, "get_default_account_id", None)
    order_records = getattr(getattr(system, "order_adapter", None), "durable_order_records", None)
    if router is None or not callable(account) or not callable(order_records):
        return None
    return ProvenRepair(
        client,
        system.position_store,
        account_id=lambda: str(account() or ""),
        order_records=order_records,
        router=router,
        audit_path=lambda: manual_latches.latch_dir() / manual_latches.AUDIT_FILE,
    )


def _engage_auto_recovery(system: Any, order_mode: str) -> bool:
    """Boot into HALT under the boot-recovery hold when automatic restart recovery is on.

    Runs before the order session logs in and before any order service
    starts, so nothing can dispatch a NEW order ahead of the hold. Sets
    ``startup_verifier.keep_local_on_mismatch`` so a checkpoint/broker quantity
    mismatch restores the checkpoint's lots, for the coordinator to compare and a
    person to decide on, instead of latching the kill switch, and marks the store unverified: no checkpoint is written
    until the coordinator arms. ``HFT_AUTO_RECOVERY_ENABLED=0`` restores the
    legacy latch-and-operator path.
    """
    from hft_platform.execution.auto_recovery import (
        AutoRecoveryConfig,
        AutoRecoveryCoordinator,
        auto_recovery_enabled,
    )

    if not auto_recovery_enabled():
        logger.warning("auto_recovery_disabled_legacy_recovery_latch_in_force")
        return False
    if getattr(system, "storm_guard", None) is None:
        logger.critical("auto_recovery_unavailable_without_storm_guard")
        return False
    system._auto_recovery_pending = True
    verifier = getattr(system, "startup_verifier", None)
    if verifier is not None:
        verifier.keep_local_on_mismatch = True
    runner = getattr(system, "strategy_runner", None)
    raw_exec_queue = getattr(system, "raw_exec_queue", None)
    system.auto_recovery = AutoRecoveryCoordinator(
        repair=_proven_repair(system),
        client=system.order_client,
        position_store=system.position_store,
        storm_guard=system.storm_guard,
        order_mode=order_mode,
        account_id=str(getattr(system.registry, "account_id", "") or getattr(system.registry, "broker_id", "") or ""),
        config=AutoRecoveryConfig.from_env(),
        exec_backlog=(raw_exec_queue.qsize if raw_exec_queue is not None else None),
        strategies=(lambda: list(getattr(runner, "strategies", None) or [])),
        on_armed=lambda: _on_auto_recovery_armed(system),
    )
    _bind_hotpath_recovery(system)
    system.auto_recovery.engage()
    recon = getattr(system, "recon_service", None)
    if recon is not None:
        coordinator = system.auto_recovery
        recon.boot_recovery_undecided = lambda: coordinator.first_verdict_pending
    binder = getattr(getattr(system, "order_adapter", None), "set_restart_recovery", None)
    if callable(binder):
        binder(system.auto_recovery)
    return True


def _start_auto_recovery(system: Any) -> None:
    """Run the coordinator beside the order path; it retries until it arms.

    Started after exec_router so fills for orders found at restart are
    applied (and recorded) before the store is compared with the broker.
    The coordinator never raises out of ``run``: every failure keeps HALT
    and is retried with backoff.
    """
    coordinator = system.auto_recovery
    if coordinator is None:
        return
    logger.info("checkpoint_writer_deferred_until_auto_recovery_arms")
    system._start_service("auto_recovery", coordinator.run())


def _on_auto_recovery_armed(system: Any) -> None:
    """The store now matches the broker: persist it from here on."""
    system._auto_recovery_pending = False
    if system._recovery_halted:
        return
    if os.getenv("HFT_CHECKPOINT_ENABLED", "1") == "1" and system.checkpoint_writer and system.running:
        if "checkpoint_writer" not in system.tasks:
            system._start_service("checkpoint_writer", system.checkpoint_writer.run())


class HFTSystem:
    # Latched reference instrument for the drift-burst detector (see
    # ``_drift_burst_book``). Empty until the first book with a valid mid.
    _drift_burst_symbol: str

    # Largest idle-probe overshoot since the supervisor last read it, and how
    # many probe samples have been taken. Class-level defaults so instances
    # built without ``__init__`` (tests use ``__new__``) still read cleanly, and
    # so the supervisor can tell "the loop was clean" (peak 0.0, samples > 0)
    # from "the probe never ran" (samples == 0), which must fall back rather
    # than report a confident zero.
    _loop_probe_peak_ms: float = 0.0
    _loop_probe_samples: int = 0

    # Edge state for ``_log_mtm_completeness``: what the last supervisor tick
    # reported about the mark-to-market's completeness, so a condition that
    # lasts days costs one line plus a periodic reminder rather than one line
    # per second. ``None`` means nothing has been reported yet, which is
    # distinct from "reported complete". Class-level for the same reason as the
    # probe counters above.
    _mtm_last_incomplete: bool | None = None
    _mtm_last_unpriced: tuple[str, ...] = ()
    _mtm_incomplete_ticks: int = 0
    _mtm_last_log_tick: int = 0
    _mtm_repeat_ticks: int = DEFAULT_MTM_INCOMPLETE_REPEAT_TICKS

    # -- Typed helpers to replace hasattr probes ----------------------------------

    # A book older than this is not a price to close a position at: outside
    # trading hours an IOC is rejected, and repeated rejects trip the breaker.
    _LOSS_EXIT_MAX_BOOK_AGE_NS: int = 30 * 1_000_000_000

    # Durable manual latches present at the last supervise tick (name -> reason).
    # Replaced, never mutated, so the class-level default is never shared state.
    _manual_latches_active: Mapping[str, str] = MappingProxyType({})
    _adoption_started: str = ""
    # The daily-loss manual latch was written for the stop now latched.
    _daily_loss_latch_published: bool = False
    _daily_loss_unknown: str = ""
    _daily_loss_unknown_published: bool = False
    # Last document written to daily_loss_state; None before the first write.
    _daily_loss_state_written: dict[str, Any] | None = None
    _daily_loss_save: asyncio.Task[None] | None = None
    _daily_loss_save_started_s: float = 0.0
    _DAILY_LOSS_SAVE_OVERDUE_S: float = 10.0
    _daily_loss_restore_done: bool = False
    # The operator flatten (``hft ops flatten``) this process is working on:
    # symbol -> platform net qty when it was claimed, and when it gives up.
    _operator_flatten_initial: Mapping[str, int] = MappingProxyType({})
    _operator_flatten_deadline_ns: int = 0
    # ``initiated_ns`` of the claimed request: its id, so a newer request
    # written meanwhile is not overwritten with this one's result.
    _operator_flatten_request_id: int = 0
    _flatten_gate: FlattenGate | None = None
    # The kill switch is holding open positions it may not close; logged once.
    _kill_flatten_blocked_logged: bool = False
    # Who wrote the present kill-switch file, refreshed every supervise tick.
    _kill_switch_actor: str = ""

    def _daily_loss_validator(self) -> DailyLossLimitValidator | None:
        risk_engine = getattr(self, "risk_engine", None)
        for v in getattr(risk_engine, "validators", None) or ():
            if isinstance(v, DailyLossLimitValidator):
                return v
        return None

    @staticmethod
    def _audit_engine_start(storm_guard: Any) -> None:
        """Write one ``old_state="BOOT"`` row to ``audit.guardrail_log``.

        A restart resets StormGuard to NORMAL without a transition, so the
        table read as if a HALT before a restart lasted until the next row:
        state durations across a boot were overstated, and a restart that
        re-armed trading left no trace. Written before the kill-switch and latch
        restores below, so their HALT rows sort after it.
        """
        try:
            from hft_platform.recorder.audit import get_audit_writer

            state = getattr(getattr(storm_guard, "state", None), "name", "UNKNOWN")
            get_audit_writer().log_guardrail_transition(
                {"old_state": "BOOT", "new_state": state, "reason": "engine_start"}
            )
        except Exception as exc:  # noqa: BLE001 - an audit row must never block boot
            logger.warning("audit_engine_start_failed", error=str(exc))

    def _restore_daily_loss_state(self) -> None:
        """Load today's daily-loss state at boot, before anything can dispatch.

        A document from an earlier trading day is ignored (the roll would have
        cleared it). An unreadable one, or one from a later day than the clock
        names, leaves today's loss unknown: that latches ``daily_loss_unknown``.
        While that latch stands the saved loss is kept whatever day it is from.
        """
        validator = self._daily_loss_validator()
        if validator is None:
            return
        self._daily_loss_restore_done = True
        validator.watch_clock()
        try:
            self._daily_loss_unknown = manual_latches.active().get(manual_latches.DAILY_LOSS_UNKNOWN, "")
            self._daily_loss_unknown_published = bool(self._daily_loss_unknown)
        except Exception as exc:  # noqa: BLE001 - run() holds HALT on the same error
            logger.critical("manual_latch_dir_unreadable_at_boot", error=str(exc))
            self._daily_loss_unknown = "LATCH_UNREADABLE"
        try:
            document = daily_loss_state.load()
            if document is None:
                return
            if validator.state_is_from_a_later_day(document["validator"]):
                self._hold_daily_loss_unknown("STATE_FROM_A_LATER_DAY")
            restored = validator.restore_state(document["validator"], distrust_clock=bool(self._daily_loss_unknown))
        except Exception as exc:  # noqa: BLE001 - boot continues, in HALT
            logger.critical(
                "daily_loss_state_unreadable_at_boot",
                path=str(daily_loss_state.state_path()),
                error=str(exc),
                consequence="today's realized loss is unknown; HALT until `hft risk rearm daily_loss_unknown`",
            )
            self._hold_daily_loss_unknown("STATE_UNREADABLE")
            daily_loss_state.keep_unreadable()
            return
        restore_counted = getattr(getattr(self, "exec_service", None), "restore_counted_fills", None)
        if callable(restore_counted):
            counted = document.get("counted_fills")
            restore_counted(counted if restored or isinstance(counted, list) else [])
        if restored:
            self._daily_loss_latch_published = bool(document.get("latch_published", False))
            logger.warning(
                "daily_loss_state_restored",
                halt_triggered=validator.halt_triggered,
                halt_reason=validator.halt_reason,
                accumulated=validator.export_state()["accumulated"],
            )
        else:
            logger.info("daily_loss_state_from_previous_day_ignored")

    def _hold_daily_loss_unknown(self, reason: str) -> None:
        """Latch HALT until an operator vouches for today's loss. Blocking IO; retried every supervise tick."""
        self._daily_loss_unknown = self._daily_loss_unknown or reason
        if self._daily_loss_unknown_published:
            return
        try:
            manual_latches.activate(manual_latches.DAILY_LOSS_UNKNOWN, self._daily_loss_unknown, actor="engine")
            self._daily_loss_unknown_published = True
        except Exception as exc:  # noqa: BLE001 - _with_daily_loss_unknown holds HALT without the file
            logger.error("daily_loss_unknown_latch_write_failed", error=str(exc))

    def _with_daily_loss_unknown(self, latches: Mapping[str, str]) -> Mapping[str, str]:
        """Add the latch while its file could not be written; notice that an operator removed it."""
        name = manual_latches.DAILY_LOSS_UNKNOWN
        if not self._daily_loss_unknown or name in latches:
            return latches
        if not self._daily_loss_unknown_published:
            return {**latches, name: self._daily_loss_unknown}
        validator = self._daily_loss_validator()
        if validator is not None:
            validator.watch_clock()
        logger.warning("daily_loss_unknown_released", reason=self._daily_loss_unknown)
        self._daily_loss_unknown = ""
        self._daily_loss_unknown_published = False
        return latches

    def _apply_manual_latches(self, latches: Mapping[str, str]) -> None:
        """Hold HALT while any manual latch file is present; release when none is."""
        latches = self._with_daily_loss_unknown(latches)
        self._manual_latches_active = MappingProxyType(dict(latches))
        if latches and self.storm_guard.state != StormGuardState.HALT:
            summary = ", ".join(f"{name}={reason}" for name, reason in sorted(latches.items()))
            self.storm_guard.trigger_halt(f"MANUAL_LATCH: {summary}")
            logger.critical("Manual latch present - HALT", latches=dict(latches))
        self.storm_guard.set_manual_latch_hold(bool(latches))
        self.storm_guard.set_position_conflict(
            "latch", manual_latches.RECONCILIATION_MISMATCH in latches or "unreadable" in latches
        )
        metrics = getattr(self.storm_guard, "metrics", None)
        gauge = getattr(metrics, "manual_latch_active", None)
        if gauge is not None:
            for name in manual_latches.LATCH_NAMES:
                gauge.labels(latch=name).set(1 if name in latches else 0)

    async def _sync_manual_latches(self) -> None:
        """Supervise-tick half of the durable latches. Disk IO runs in threads.

        1. A daily stop latched on the hard limit becomes a manual latch file,
           once per stop.
        2. The validator state is persisted when it changed
           (``_persist_daily_loss_state`` says when this tick waits for it).
        3. The latch files present set the hold. A failed read keeps the last
           known set: an IO error is not an operator's release.
        """
        validator = self._daily_loss_validator()
        if validator is not None:
            if validator.clock_suspect or self._daily_loss_unknown:
                await asyncio.to_thread(self._hold_daily_loss_unknown, "CLOCK_JUMPED")
            if not validator.halt_triggered:
                self._daily_loss_latch_published = False
            elif validator.halt_reason == "DAILY_LOSS_LIMIT" and not self._daily_loss_latch_published:
                try:
                    await asyncio.to_thread(
                        manual_latches.activate,
                        manual_latches.DAILY_LOSS,
                        "DAILY_LOSS_LIMIT",
                        actor="engine",
                    )
                    self._daily_loss_latch_published = True
                except Exception as exc:  # noqa: BLE001 - retried next tick; the in-memory hold stands
                    logger.error("daily_loss_latch_write_failed", error=str(exc))
            document = self._daily_loss_document(validator)
            if document != self._daily_loss_state_written:
                await self._persist_daily_loss_state(validator, document)
            if not validator.halt_triggered and manual_latches.DAILY_LOSS in self._manual_latches_active:
                await self._release_daily_loss_latch_after_roll(int(validator.export_state()["boundary_ns"]))
        try:
            latches = await asyncio.to_thread(manual_latches.active)
        except Exception as exc:  # noqa: BLE001 - keep the last known set
            logger.error("manual_latch_read_failed", error=str(exc))
            latches = dict(self._manual_latches_active)
        self._apply_manual_latches(latches)
        if manual_latches.RECONCILIATION_MISMATCH in latches:
            await self._start_approved_adoption()

    def _daily_loss_document(self, validator: DailyLossLimitValidator) -> dict[str, Any]:
        document = {"validator": validator.export_state(), "latch_published": self._daily_loss_latch_published}
        counted_fills = getattr(getattr(self, "exec_service", None), "counted_fills", None)
        if callable(counted_fills):
            document["counted_fills"] = counted_fills()
        return document

    async def _persist_daily_loss_state(self, validator: DailyLossLimitValidator, document: dict[str, Any]) -> None:
        """Save the document; wait for the disk only when more than the counted fills changed.

        The position stop, the operator flatten, ``StormGuard.update`` and the kill-switch
        check come later in the same tick. Every fill changes this document, and on THESHOW
        (2026-12-17..31) the tick took over a second in 21% of the minutes with 15 or more
        orders. Trading goes on during the write either way, so what a crash can lose is
        the same. At most one save runs, so an older document never lands on a newer one;
        a later change is compared again next tick. A latch, a day roll or a soft limit is
        on disk before the tick goes on, as before.
        """
        if not self._only_counted_fills_changed(self._daily_loss_state_written, document):
            await self._save_daily_loss_state_in_order(validator)
            return
        saving = self._daily_loss_save
        if saving is None or saving.done():
            self._start_daily_loss_save(document)
            return
        overdue_s = asyncio.get_running_loop().time() - self._daily_loss_save_started_s
        if overdue_s >= self._DAILY_LOSS_SAVE_OVERDUE_S:
            logger.error("daily_loss_state_write_overdue", waited_s=round(overdue_s, 1))

    def _start_daily_loss_save(self, document: dict[str, Any]) -> asyncio.Task[None]:
        self._daily_loss_save_started_s = asyncio.get_running_loop().time()
        self._daily_loss_save = asyncio.create_task(self._save_daily_loss_state(document))
        return self._daily_loss_save

    async def _save_daily_loss_state_in_order(self, validator: DailyLossLimitValidator) -> None:
        """Save the state as it is once no other save runs, and wait for it.

        ``asyncio.wait`` and not ``await task``: cancelling this caller must not mark the save
        as done while its thread still writes, or the next save could land before it.
        """
        while (saving := self._daily_loss_save) is not None and not saving.done():
            await asyncio.wait({saving})
        document = self._daily_loss_document(validator)
        if document != self._daily_loss_state_written:
            await asyncio.wait({self._start_daily_loss_save(document)})

    async def _save_daily_loss_state_at_stop(self) -> None:
        """Save what the last tick did not see. Runs after the last fill and before the dedup window is saved.

        The dedup window and the position checkpoint already include those fills, so the next
        boot would drop a broker replay of them: a loss missing here never comes back.

        Nothing is saved before boot has read the file: that would put an empty day over today's loss.

        Ten short waits, not one long one: a broker call that holds the GIL can outlast the
        whole limit, and then it uses up one of them instead of the time the disk was given.
        """
        validator = self._daily_loss_validator() if self._daily_loss_restore_done else None
        if validator is None:
            return
        saving = asyncio.create_task(self._save_daily_loss_state_in_order(validator))
        for _ in range(10):
            done, _pending = await asyncio.wait({saving}, timeout=self._DAILY_LOSS_SAVE_OVERDUE_S / 10)
            if done:
                break
        else:
            saving.cancel()
            logger.error("daily_loss_state_write_overdue", waited_s=self._DAILY_LOSS_SAVE_OVERDUE_S)
        document = self._daily_loss_document(validator)
        if document != self._daily_loss_state_written:
            logger.critical(
                "daily_loss_state_not_saved_at_shutdown",
                accumulated=document["validator"]["accumulated"],
                consequence="the next boot starts from an older loss for today",
            )

    async def _save_daily_loss_state(self, document: dict[str, Any]) -> None:
        try:
            await asyncio.to_thread(daily_loss_state.save, document)
            self._daily_loss_state_written = document
        except Exception as exc:  # noqa: BLE001 - still different from the written one, so retried next tick
            logger.error("daily_loss_state_write_failed", error=str(exc))

    @staticmethod
    def _only_counted_fills_changed(written: dict[str, Any] | None, document: dict[str, Any]) -> bool:
        def rest(state: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
            return (
                {key: value for key, value in state.items() if key not in ("validator", "counted_fills")},
                {key: value for key, value in state["validator"].items() if key != "accumulated"},
            )

        return written is not None and rest(written) == rest(document)

    async def _start_approved_adoption(self) -> None:
        """Run the recovery sequence once when an operator approved the broker's positions.

        The sequence itself checks the approval again before it replaces anything
        (``AutoRecoveryCoordinator._refuse_unapproved_conflict``); this only starts it on a
        running engine, where boot would not.
        """
        try:
            approved = await asyncio.to_thread(manual_latches.confirmation, manual_latches.RECONCILIATION_MISMATCH)
        except OSError as exc:
            logger.error("adoption_approval_read_failed", error=str(exc))
            return
        started = "" if approved is None else f"{approved['token']}:{approved.get('timestamp_ns')}"
        if approved is None or approved["adopt_broker"] is not True or self._adoption_started == started:
            return
        coordinator = getattr(self, "auto_recovery", None)
        if coordinator is None:
            logger.error("adoption_needs_auto_recovery", enable="HFT_AUTO_RECOVERY_ENABLED=1, then restart")
            self._adoption_started = started
        elif coordinator.escalate("POSITION_ADOPTION_APPROVED"):
            logger.warning("broker_position_adoption_started", actor=approved["actor"])
            self._adoption_started = started

    def _attach_halt_causes(self) -> None:
        cooldown_s = os.getenv("HFT_STORMGUARD_HALT_COOLDOWN_S", "60")
        causes = halt_causes.HaltCauses(cooldown_ns=int(float(cooldown_s) * 1_000_000_000))
        self.storm_guard.attach_halt_causes(causes)
        if causes.is_open():
            logger.critical(
                "halt_causes_restored_at_boot", causes=causes.reasons(), release="hft risk latches; hft risk rearm"
            )

    async def _sync_halt_causes(self) -> None:
        """Supervise-tick half of ``risk/halt_causes.py``: make them durable, end those that may."""
        causes = getattr(self.storm_guard, "halt_causes", None)
        if not isinstance(causes, halt_causes.HaltCauses) or not causes.is_open():
            return
        try:
            confirmations = await asyncio.to_thread(causes.sync)
            for name, last_ns, reason, actor in causes.releasable(
                self._halt_cause_probes(), confirmations, self._daily_loss_day_rolled
            ):
                await asyncio.to_thread(causes.release, name, last_ns, reason=reason, actor=actor)
        except (OSError, RuntimeError, ValueError) as exc:
            logger.error("halt_cause_sync_failed", error=repr(exc), consequence="HALT is held; retried next tick")

    def _daily_loss_day_rolled(self, triggered_ns: int) -> bool:
        """The stop of an earlier trading day, which the validator has released for this one."""
        validator = self._daily_loss_validator()
        if validator is None or validator.halt_triggered:
            return False
        return triggered_ns < int(validator.export_state()["boundary_ns"])

    def _halt_cause_probes(self) -> dict[str, Callable[[], bool]]:
        """For each cause that may end on its own, whether its fault is gone right now.

        Every probe reads the counter or queue whose limit raised the HALT.
        """

        def roomy(queue: Any) -> bool:
            limit = int(getattr(queue, "maxsize", 0) or 0)
            return queue is not None and (limit <= 0 or queue.qsize() * 2 <= limit)

        def intents_flow() -> bool:
            queue = self.intent_channel if self.gateway_service is not None else self.risk_queue
            return roomy(queue) and self.strategy_runner._queue_full_consecutive == 0

        def shards_alive() -> bool:
            shards = getattr(self.md_service, "_md_shards", None)
            return shards is None or shards.healthy() is True

        return {
            "order_queue_full": lambda: roomy(self.order_queue),
            "risk_queue_full": intents_flow,
            "event_bus_overflow": lambda: self.bus._overflow_count == 0,
            "raw_queue_drops": lambda: roomy(self.raw_queue) and self.md_service._raw_consecutive_drops == 0,
            "md_worker_crash": shards_alive,
            "reconciliation_unavailable": lambda: self.recon_service.answered_recently(),
            "component_crash": self._supervised_services_run,
            halt_causes.POSITIONS_RECONCILED: lambda: self.recon_service.positions_reconciled(),
        }

    def _supervised_services_run(self) -> bool:
        """No supervised task is down, except the two HALT itself stops cleanly."""
        for name, _component, _factory in self._iter_supervised_services():
            task = self.tasks.get(name)
            if task is None or not task.done():
                continue
            if name not in ("order", "exec_gateway") or task.cancelled() or task.exception() is not None:
                return False
        return True

    @staticmethod
    async def _latch_unproven_recovery(source: str, mismatches: Any) -> None:
        """The recovery could not say what the platform held: a person has to, before it trades."""
        try:
            await asyncio.to_thread(
                manual_latches.activate,
                manual_latches.RECONCILIATION_MISMATCH,
                f"STARTUP_RECOVERY_UNPROVEN: {source}",
                actor="engine:startup",
                evidence={"mismatches": mismatches},
            )
        except (OSError, RuntimeError) as exc:
            logger.critical("startup_recovery_latch_write_failed", error=str(exc))

    @staticmethod
    async def _release_daily_loss_latch_after_roll(boundary_ns: int) -> None:
        """Release a daily-loss latch written before the current trading day began.

        The validator has already released its own stop for the day (it does
        so only on a complete valuation), so the latch is all that still holds
        HALT. A latch written after the 05:00 boundary is today's stop and
        stays. An unreadable latch has no date to compare and stays too.
        """

        def _before_roll(record: Any) -> bool:
            ts = record.get("timestamp_ns") if isinstance(record, dict) else None
            return type(ts) is int and ts < boundary_ns

        try:
            released = await asyncio.to_thread(
                manual_latches.release_when,
                manual_latches.DAILY_LOSS,
                _before_roll,
                reason="trading day rolled at 05:00 Taipei",
                actor="engine:day_roll",
            )
        except Exception as exc:  # noqa: BLE001 - retried next tick; the latch still holds HALT
            logger.error("daily_loss_latch_release_failed", error=str(exc))
            return
        if released:
            logger.warning("daily_loss_latch_released_at_day_roll", boundary_ns=boundary_ns)

    def _run_loss_exit(self) -> None:
        """Submit the FORCE_FLAT intents ``LossExitController`` says are due.

        Inputs come from the validators that own the policy: the daily-loss
        validator's latched stop and per-position loss limit, and the expiry
        validator's cutoff. ``loss_exit.enabled: false`` in the risk config
        turns the exit off at the next SIGHUP reload, without a restart.
        """
        controller = getattr(self, "_loss_exit", None)
        risk_engine = getattr(self, "risk_engine", None)
        if controller is None or risk_engine is None:
            return
        operator_symbols = frozenset(self._operator_flatten_initial)
        # The config switch turns the automatic triggers off; an operator's
        # explicit flatten request still runs.
        auto_enabled = bool(
            ((getattr(risk_engine, "config", None) or {}).get("loss_exit", {}) or {}).get("enabled", True)
        )
        if not auto_enabled and not operator_symbols:
            controller.forget_blind()
            return
        lob = getattr(self.md_service, "lob", None)
        if lob is None:
            return
        daily = expiry = None
        for v in risk_engine.validators:
            if isinstance(v, DailyLossLimitValidator):
                daily = v
            elif isinstance(v, ExpiringContractValidator):
                expiry = v
        now_ns = timebase.now_ns()
        max_age_ns = self._LOSS_EXIT_MAX_BOOK_AGE_NS

        def _l1(symbol: str) -> tuple[int, int] | None:
            top = lob.get_l1_scaled(symbol)
            if top is None or now_ns - int(top[0]) > max_age_ns:
                return None
            return int(top[1]), int(top[2])

        positions = [
            OpenPosition(p.strategy_id, p.symbol, int(p.net_qty), int(p.avg_price_scaled))
            # Includes lots recovered at startup that have not traded since: a
            # carried lot in a month the strategy rolled away from would
            # otherwise be invisible to every trigger.
            for p in self.position_store.snapshot_open_positions().values()
            if p.net_qty
        ]
        kill = auto_enabled and bool(getattr(getattr(self, "storm_guard", None), "kill_switch_hold", False))
        # Evaluated with the switch off too, so the gauge returns to 0.
        kill_flatten = self._kill_switch_may_flatten(kill and bool(positions)) and kill
        # Called with no positions too: that is what clears the retry
        # bookkeeping of symbols that have since closed.
        meta = self.position_store.metadata
        intents = controller.plan(
            now_ns=now_ns,
            positions=positions,
            # The manual latch outlives the validator's own flag (it survives
            # the day roll and a restart); while it holds HALT, the exit must
            # keep working or the stop freezes the book it was meant to close.
            daily_halt=auto_enabled
            and (
                bool(daily is not None and daily.halt_triggered)
                or manual_latches.DAILY_LOSS in self._manual_latches_active
            ),
            position_loss_limit_scaled=daily.position_loss_limit_scaled if auto_enabled and daily is not None else 0,
            expiry_enabled=auto_enabled and bool(expiry is not None and expiry.enabled),
            expiry_cutoff_minute=expiry.cutoff_minute if expiry is not None else DEFAULT_EXPIRY_CUTOFF_MINUTE,
            l1=_l1,
            multiplier=meta.contract_multiplier,
            tick_size=meta.tick_size_scaled,
            operator_symbols=operator_symbols,
            kill_switch=kill_flatten,
        )
        # One call per tick: each call drops the cancel retry bookkeeping of
        # orders it was not given, so two would reset each other's throttle.
        if kill:
            intents.extend(controller.cancel_intents(self._resting_orders(), now_ns, trigger=TRIGGER_KILL_SWITCH))
        elif operator_symbols or intents:
            closing = operator_symbols | {intent.symbol for intent in intents}
            resting = [o for o in self._resting_orders() if o[2] in closing]
            intents.extend(controller.cancel_intents(resting, now_ns))
        if getattr(getattr(self, "storm_guard", None), "position_conflict", False) is True:
            intents = [intent for intent in intents if intent.intent_type == IntentType.CANCEL]
        # With the gateway on, RiskEngine.run() is never started and nothing
        # reads risk_queue: the exits must enter where the gateway listens.
        intent_channel = getattr(self, "intent_channel", None)
        gateway_on = getattr(self, "gateway_service", None) is not None and intent_channel is not None
        exit_queue: Any = intent_channel if gateway_on else self.risk_queue
        submit = getattr(exit_queue, "submit_nowait", None) or exit_queue.put_nowait
        for intent in intents:
            try:
                submit(intent)
            except Exception as e:
                logger.error(
                    "loss_exit_submit_failed",
                    symbol=intent.symbol,
                    strategy_id=intent.strategy_id,
                    reason=intent.reason,
                    error=str(e),
                )

    def _kill_switch_may_flatten(self, positions_open: bool) -> bool:
        """Whether the kill switch may close the book now, and say so when it may not.

        Only for a switch a person set (``_KILL_FLATTEN_ACTORS``; never the
        startup recovery gate, whose position store is not trusted) and only on
        evidence that the book is right: a reconciliation within
        ``max(15 s, 3 sync intervals)`` that found every platform position equal
        to the broker's. Otherwise the switch only stops trading; the gauge
        ``kill_switch_flatten_blocked`` (alert ``KillSwitchFlattenBlocked``)
        says positions are being held unclosed.
        """
        recon = getattr(self, "recon_service", None)
        verified_ns = int(getattr(recon, "positions_verified_mono_ns", 0) or 0)
        interval_s = float(getattr(recon, "check_interval_s", 5.0) or 5.0)  # precision-ok
        max_age_ns = int(max(15.0, 3 * interval_s) * 1_000_000_000)
        verified = verified_ns > 0 and time.monotonic_ns() - verified_ns <= max_age_ns
        actor = self._kill_switch_actor
        by_operator = not getattr(self, "_recovery_halted", False) and actor in _KILL_FLATTEN_ACTORS
        blocked = positions_open and not (verified and by_operator)
        try:
            MetricsRegistry.get().kill_switch_flatten_blocked.set(1 if blocked else 0)
        except Exception as exc:  # noqa: BLE001 - the gauge must never stop the exit
            logger.warning("kill_switch_flatten_blocked_gauge_failed", error=str(exc))
        if blocked and not self._kill_flatten_blocked_logged:
            logger.critical(
                "kill_switch_flatten_blocked",
                reason=(
                    "no recent reconciliation confirmed the positions against the broker"
                    if by_operator
                    else "the kill switch was not set by an operator"
                ),
                actor=actor,
                verified_age_s=(time.monotonic_ns() - verified_ns) / 1e9 if verified_ns else None,
            )
        self._kill_flatten_blocked_logged = blocked
        return verified and by_operator

    def _resting_orders(self) -> list[tuple[str, str, str]]:
        """``(order_key, strategy_id, symbol)`` for each order the broker holds open.

        Read on the event loop, where every writer of ``live_orders`` runs, so
        the copy is consistent. Entries still waiting for the broker's answer
        have no contract yet and are taken on a later tick.
        """
        live = getattr(getattr(self, "order_adapter", None), "live_orders", None) or {}
        orders: list[tuple[str, str, str]] = []
        for order_key, trade in list(live.items()):
            contract = getattr(trade, "contract", None)
            if contract is None:
                continue
            orders.append((str(order_key), str(order_key).split(":", 1)[0], str(getattr(contract, "code", "") or "")))
        return orders

    def _platform_net_by_symbol(self) -> dict[str, int]:
        """Platform-wide net quantity per symbol, recovered lots included.

        A FORCE_FLAT closes this whole net, whichever strategy holds it.
        """
        net: dict[str, int] = {}
        for p in self.position_store.snapshot_open_positions().values():
            if p.net_qty:
                net[p.symbol] = net.get(p.symbol, 0) + int(p.net_qty)
        return {sym: qty for sym, qty in net.items() if qty}

    async def _sync_operator_flatten(self) -> None:
        """Serve ``hft ops flatten``: claim the request, track it, write back the outcome.

        The orders themselves come from ``_run_loss_exit`` (``operator_flatten``
        trigger), so they take the same path, price protection and retry as
        every other platform exit. The request is finished from the position
        store, not from orders sent: COMPLETED once every named symbol is flat,
        or at the deadline with the symbols still open counted as partially
        closed or failed; FAILED at the deadline while an order is still
        unacknowledged. Every write-back names the request it answers. File IO
        runs in threads.
        """
        gate = self._flatten_gate
        if gate is None:
            gate = self._flatten_gate = FlattenGate()
        if self._operator_flatten_initial:
            await self._finish_operator_flatten_if_due(gate)
            return
        req = await asyncio.to_thread(gate.read_request)
        if req is None:
            return
        if req.status == FlattenStatus.PROCESSING:
            # Claimed by an earlier process that did not finish it. Its orders
            # stopped with it; say so instead of leaving the CLI waiting.
            await asyncio.to_thread(
                gate.fail,
                "engine restarted before the flatten finished; positions not confirmed",
                request_id=req.initiated_ns,
            )
            logger.error("operator_flatten_abandoned_by_restart", scope=req.scope, scope_id=req.scope_id)
            return
        if req.status != FlattenStatus.PENDING:
            return
        req = await asyncio.to_thread(gate.claim)
        if req is None:
            return
        if req.scope not in ("all", "strategy") or (req.scope == "strategy" and not req.scope_id):
            await asyncio.to_thread(
                gate.fail,
                f"unsupported flatten scope {req.scope!r} (use all, or strategy with an id)",
                request_id=req.initiated_ns,
            )
            return
        net = self._platform_net_by_symbol()
        if req.scope == "strategy":
            held = {
                p.symbol
                for p in self.position_store.snapshot_open_positions().values()
                if p.net_qty and p.strategy_id == req.scope_id
            }
            net = {sym: qty for sym, qty in net.items() if sym in held}
        logger.warning(
            "operator_flatten_started",
            scope=req.scope,
            scope_id=req.scope_id,
            deadline_s=req.deadline_s,
            symbols=dict(net),
        )
        if not net:
            await asyncio.to_thread(gate.complete, 0, 0, 0, [], request_id=req.initiated_ns)
            return
        self._operator_flatten_initial = MappingProxyType(net)
        self._operator_flatten_deadline_ns = timebase.now_ns() + max(1, int(req.deadline_s)) * 1_000_000_000
        self._operator_flatten_request_id = req.initiated_ns

    async def _finish_operator_flatten_if_due(self, gate: FlattenGate) -> None:
        initial = self._operator_flatten_initial
        net = self._platform_net_by_symbol()
        remaining = {sym: net[sym] for sym in initial if net.get(sym, 0) != 0}
        # Flat is not done while an order in the symbol can still fill and
        # reopen it: those are being cancelled (``_run_loss_exit``) and count
        # as open until the broker confirms. So does an order not yet
        # acknowledged, whose symbol is not known yet.
        live = getattr(getattr(self, "order_adapter", None), "live_orders", None) or {}
        unacked = any(
            getattr(trade, "contract", None) is None and not is_platform_exit(str(key)) for key, trade in live.items()
        )
        working = {sym for key, _, sym in self._resting_orders() if sym in initial and not is_platform_exit(key)}
        for sym in working:
            remaining.setdefault(sym, net.get(sym, 0))
        if (remaining or unacked) and timebase.now_ns() < self._operator_flatten_deadline_ns:
            return
        partial = sorted(sym for sym, qty in remaining.items() if _reduced_on_the_same_side(initial[sym], qty))
        failed = sorted(sym for sym in remaining if sym not in partial)
        request_id = self._operator_flatten_request_id
        if unacked:
            # Flat books prove nothing while an order the broker has not
            # acknowledged can still fill: its symbol is not even known yet.
            written = await asyncio.to_thread(
                gate.fail,
                "orders still awaiting the broker's acknowledgement at the deadline; positions not confirmed",
                sorted(remaining),
                request_id=request_id,
            )
        else:
            written = await asyncio.to_thread(
                gate.complete,
                len(initial) - len(remaining),
                len(partial),
                len(failed),
                sorted(remaining),
                request_id=request_id,
            )
        if not written:
            # A new request replaced this one in the file; it is claimed next
            # tick. This one's outcome is in the log line below only.
            logger.warning("operator_flatten_superseded", request_id=self._operator_flatten_request_id)
        log = logger.error if remaining or unacked else logger.warning
        log(
            "operator_flatten_finished",
            unacknowledged_orders=unacked,
            fully_closed=len(initial) - len(remaining),
            partially_closed=partial,
            failed=failed,
            still_open=remaining,
        )
        self._operator_flatten_initial = MappingProxyType({})
        self._operator_flatten_deadline_ns = 0
        self._operator_flatten_request_id = 0

    @staticmethod
    def _get_max_feed_gap_s(md_service: Any) -> float:
        """Return max feed gap from market data service, or 0.0 if unavailable."""
        client = getattr(md_service, "client", None)
        if client is not None and hasattr(client, "get_healthy_feed_gap_s"):
            gap = client.get_healthy_feed_gap_s()
            within_fn = getattr(md_service, "within_reconnect_window", None)
            if within_fn is not None and not within_fn():
                return 0.0
            return float(gap)
        fn = getattr(md_service, "get_max_feed_gap_s", None)
        if fn is None:
            return 0.0
        gap = fn()
        within_fn = getattr(md_service, "within_reconnect_window", None)
        if within_fn is not None and not within_fn():
            return 0.0
        return float(gap)

    def _publish_feed_gaps(self, metrics: Any, gauge: Any) -> None:
        """Set one gauge per tracked symbol and drop those no longer tracked.

        A reconnect clears the tracker; a series left behind would report its
        last gap for ever.
        """
        previous = getattr(self, "_feed_gap_published", set[str]())
        published: set[str] = set()
        for symbol, gap in self._get_feed_gaps_by_symbol(self.md_service).items():
            capped = metrics.cap_symbol(symbol) if metrics else symbol
            gauge.labels(symbol=capped).set(gap)
            published.add(capped)
        for stale in previous - published:
            gauge.remove(stale)
        self._feed_gap_published = published

    @staticmethod
    def _get_feed_gaps_by_symbol(md_service: Any) -> Dict[str, float]:
        """Return per-symbol feed gaps, or empty dict if unavailable."""
        fn = getattr(md_service, "get_feed_gaps_by_symbol", None)
        if fn is None:
            return {}
        return fn()

    def _log_mtm_completeness(self, mtm: Any) -> None:
        """Say whether the book could be priced -- on the edge, with names.

        The supervisor ticks at 1 Hz, and this used to warn on every tick a
        position lacked a mid. On THESHOW a single stale ``TMFI6`` position
        held that state from 2026-09-07 to 2026-09-19 and produced 97,497
        ``mark-to-market incomplete`` lines in 48 hours, alongside 97,508
        ``mid_price_unavailable`` lines from the calculator -- together ~65% of
        every line the engine wrote. The condition was real and worth knowing;
        saying it 86,400 times a day is what made it unfindable, and it never
        named the instrument, so the log could not answer the only question an
        operator has.

            BEFORE (1 Hz, anonymous):
              t+0s   mark-to-market incomplete  priced=0 unpriced=1
              t+1s   mark-to-market incomplete  priced=0 unpriced=1
              ...    x 86,400 per day, x 13 days     <- which symbol? X

            AFTER (edges + hourly reminder, named):
              t+0s   mtm_incomplete        unpriced=1 symbols=[TMFI6]
              t+1h   mtm_still_incomplete  ticks_incomplete=3600 symbols=[TMFI6]
              ...    (quiet)
              t+13d  mtm_complete          priced=1   <- recovery is an event too

        Three things break the silence, because each is new information:
        entering the state, the *set* of unpriced symbols changing while in it,
        and leaving it. A periodic reminder is kept on purpose -- a condition
        that blocks the daily stop from releasing must not be invisible to
        ``docker logs --since 1h``.
        """
        incomplete = not mtm.complete
        symbols = tuple(getattr(mtm, "unpriced_symbols", ()) or ())
        was_incomplete = self._mtm_last_incomplete

        if incomplete:
            if was_incomplete is not True:
                self._mtm_incomplete_ticks = 0
                self._mtm_last_log_tick = 0
            self._mtm_incomplete_ticks += 1
            changed = was_incomplete is not True or symbols != self._mtm_last_unpriced
            interval = self._mtm_repeat_ticks
            due = interval > 0 and self._mtm_incomplete_ticks - self._mtm_last_log_tick >= interval
            if changed or due:
                logger.warning(
                    "mtm_incomplete" if changed else "mtm_still_incomplete",
                    priced=mtm.priced,
                    unpriced=mtm.unpriced,
                    symbols=list(symbols),
                    ticks_incomplete=self._mtm_incomplete_ticks,
                    hint="daily stop cannot release while the book is unpriceable",
                )
                self._mtm_last_log_tick = self._mtm_incomplete_ticks
        elif was_incomplete:
            logger.info(
                "mtm_complete",
                priced=mtm.priced,
                recovered_symbols=list(self._mtm_last_unpriced),
                ticks_incomplete=self._mtm_incomplete_ticks,
            )
            self._mtm_incomplete_ticks = 0
            self._mtm_last_log_tick = 0

        self._mtm_last_incomplete = incomplete
        self._mtm_last_unpriced = symbols

    @staticmethod
    def _set_service_running(service: Any, value: bool) -> None:
        """Set the ``running`` attribute on *service* if it exists."""
        if hasattr(service, "running"):
            service.running = value

    def _drift_burst_book(self, lob_engine: Any) -> Any | None:
        """Return the book of the latched drift-burst reference instrument.

        The drift-burst detector accumulates log-returns of a single price
        series. Feeding it a rotating symbol makes its t-statistic measure the
        jump between two contracts, which is how a platform-wide toxicity HALT
        ended up being driven by dict iteration order: ``lob_engine.books``
        evicts stale symbols, so the "first" entry changed over time.

        The latch is held for as long as the instrument still quotes; when it
        is evicted or goes bid-less a new one is picked and the change is
        logged, so the escalation is always attributable to a named symbol.
        """
        books = getattr(lob_engine, "books", None)
        if not books:
            return None

        current = getattr(self, "_drift_burst_symbol", "")
        if current:
            book = books.get(current)
            if book is not None and book.mid_price_x2 > 0:
                return book

        # Pick the most liquid book rather than the first one the dict happens
        # to yield. Latching fixed the *rotation* but not the *choice*: in
        # production it latched EXFH6 — a far-month contract quoting a
        # 48-point spread — and drove ~346 platform-wide toxicity bursts a day
        # off the thinnest book on the system. Relative spread is the cheapest
        # liquidity proxy the book already carries, so this needs no extra
        # state, config, or symbol list that would go stale on a roll.
        fallback_symbol = ""
        fallback_book: Any | None = None
        best_symbol = ""
        best_book: Any | None = None
        best_spread = 0
        best_mid_x2 = 0
        for symbol, book in books.items():
            mid_x2 = int(book.mid_price_x2)
            if mid_x2 <= 0:
                continue
            if fallback_book is None:
                fallback_symbol, fallback_book = symbol, book
            spread = int(book.spread)
            # A non-positive spread is a locked or half-built book, not a
            # liquidity win — it must not outrank every real two-sided quote.
            if spread <= 0:
                continue
            # spread/mid compared by cross-multiplication: integer arithmetic
            # only, per core law 4 (no float price math). The x2 factor in
            # mid_price_x2 appears on both sides and cancels.
            if best_book is None or spread * best_mid_x2 < best_spread * mid_x2:
                best_symbol, best_book, best_spread, best_mid_x2 = symbol, book, spread, mid_x2

        if best_book is not None:
            chosen_symbol, chosen_book, chosen_spread = best_symbol, best_book, best_spread
        elif fallback_book is not None:
            # Every book is locked/one-sided. Feeding the detector nothing would
            # silently disable the toxicity gate, so keep the old behaviour.
            chosen_symbol, chosen_book, chosen_spread = fallback_symbol, fallback_book, 0
        else:
            return None

        logger.info(
            "drift_burst_reference_symbol_changed",
            previous=current or None,
            symbol=chosen_symbol,
            spread_scaled=chosen_spread,
        )
        self._drift_burst_symbol = chosen_symbol
        return chosen_book

    _logouts: dict[str, asyncio.Event] | None = None
    _open_journal: AdmissionJournal | None = None

    def __init__(self, settings: Optional[Dict[str, Any]] = None):
        configure_logging()
        self.settings = settings or {}
        self.running = False
        # H9: pre-initialize loop so early broker-thread callbacks (which can
        # fire between __init__ and run()'s first tick) can do an is-None
        # check without tripping AttributeError. Assigned for real at run().
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        # In-process event-loop stall watchdog (force-exit on starvation so the
        # container restart policy recovers a spinning/hung loop). Constructed
        # and started in run(); referenced by stop_async() for clean teardown.
        self._loop_watchdog: LoopStallWatchdog | None = None
        self._fault_detector: Any = None
        self._recorder_seen_tick = False
        self._recorder_seen_bidask = False
        self._md_record_direct = os.getenv("HFT_MD_RECORD_DIRECT", "1").lower() not in {"0", "false", "no", "off"}
        self._fill_record_direct = True  # Always use direct fill recording when recorder_queue is wired
        self._order_record_direct = True  # Always use direct order recording (H5: prevent ring buffer overwrite)

        self.bootstrapper = SystemBootstrapper(self.settings)
        self.registry = self.bootstrapper.build()
        self.hotpath_assembly: Any = getattr(self.bootstrapper, "hotpath_assembly", None)
        self.order_mode = resolve_order_mode()

        self.bus = self.registry.bus
        self.raw_queue = self.registry.raw_queue
        self.raw_exec_queue = self.registry.raw_exec_queue
        self._exec_overflow_buf: collections.deque = collections.deque(maxlen=4096)
        self._EXEC_OVERFLOW_MAX: int = 4096
        self._exec_overflow_counter: int = 0
        self._exec_overflow_evicted: int = 0
        # Request ids already reported as belonging to another engine's
        # quarantine. The supervisor rescans the directory every tick and a
        # foreign request is never consumed, so without this the same file
        # would produce a warning per tick forever.
        self._foreign_rearm_request_ids: set[str] = set()
        self._exec_startup_overflow_lost: bool = False
        self.risk_queue = self.registry.risk_queue
        self.order_queue = self.registry.order_queue
        self.recorder_queue = self.registry.recorder_queue

        self.position_store = self.registry.position_store
        self.order_id_map = self.registry.order_id_map
        self.storm_guard = self.registry.storm_guard
        self.md_client = self.registry.md_client
        self.order_client = self.registry.order_client
        self.client = self.registry.client
        self.symbol_metadata = self.registry.symbol_metadata
        self.price_scale_provider = self.registry.price_scale_provider

        self.md_service = self.registry.md_service
        self.order_adapter = self.registry.order_adapter
        self.execution_gateway = self.registry.execution_gateway
        self.exec_service = self.registry.exec_service
        # D1: Wire overflow buffer to router (buffer lives on system, router drains it)
        if hasattr(self.exec_service, "set_overflow_buf"):
            self.exec_service.set_overflow_buf(self._exec_overflow_buf)
        else:
            self.exec_service._overflow_buf = self._exec_overflow_buf
        self.risk_engine = self.registry.risk_engine
        self.recon_service = self.registry.recon_service
        self.strategy_runner = self.registry.strategy_runner
        self.recorder = self.registry.recorder
        self.gateway_service = self.registry.gateway_service
        self.intent_channel = getattr(self.registry, "intent_channel", None)
        self.checkpoint_writer = getattr(self.registry, "checkpoint_writer", None)
        self.startup_verifier = getattr(self.registry, "startup_verifier", None)
        self.startup_fill_reconciler = getattr(self.registry, "startup_fill_reconciler", None)
        self.session_governor = getattr(self.registry, "session_governor", None)
        self.autonomy_monitor = getattr(self.registry, "autonomy_monitor", None)
        self.daily_report_service = getattr(self.registry, "daily_report_service", None)
        self.position_stuck_monitor = getattr(self.registry, "position_stuck_monitor", None)
        self.evidence_writer = getattr(self.registry, "evidence_writer", None) or get_shared_autonomy_evidence_writer()
        self.platform_degrade_controller = (
            getattr(self.registry, "platform_degrade_controller", None) or get_shared_platform_degrade_controller()
        )
        self.manual_rearm_gate = ManualRearmGate()
        self._last_platform_rearm_request_seen = 0.0
        # Request ids already applied to the governor, so a duplicate read of
        # the same request within one tick cannot re-arm twice.

        self.platform_degrade_inputs = getattr(
            self.registry, "platform_degrade_inputs", None
        ) or self.bootstrapper.build_platform_degrade_inputs(
            md_service=self.md_service,
            recorder=self.recorder,
            raw_queue=self.raw_queue,
            raw_exec_queue=self.raw_exec_queue,
            recorder_queue=self.recorder_queue,
            risk_queue=self.risk_queue,
            order_queue=self.order_queue,
        )
        self.platform_degrade_inputs.bind_runtime_probes(
            redis_client=getattr(self, "redis_client", None),
            redis_healthcheck=getattr(self, "redis_healthcheck", None),
        )
        self.platform_degrade_controller.evidence_writer = self.evidence_writer
        self.order_adapter.platform_degrade_controller = self.platform_degrade_controller
        self.order_adapter.position_store = self.position_store
        if hasattr(self.order_adapter, "set_storm_guard"):
            self.order_adapter.set_storm_guard(self.storm_guard)  # M1: live HALT check
        else:
            self.order_adapter._storm_guard = self.storm_guard

        # Post-reconnect: invalidate stale live orders (they are dead at broker side)
        if hasattr(self.md_service, "register_on_reconnect"):
            self.md_service.register_on_reconnect(
                lambda reason: self.order_adapter.invalidate_live_orders(reason=reason)
            )
            # Reset stale event counter after reconnect so logs are per-session
            self.md_service.register_on_reconnect(lambda reason: self.strategy_runner.reset_stale_counter())
        self.recon_service.platform_degrade_controller = self.platform_degrade_controller

        self._halt_log_mono: float = 0.0  # rate-limit HALT log to avoid spam
        # ``None`` means "not currently halted". Deliberately not 0.0: a float
        # sentinel inside the range of the clock it stores is how the STORM
        # entry stamp once broke a drawdown release that no longer exists.
        self._halt_episode_start_mono: float | None = None
        self._halt_checkpoint_written: bool = False  # write checkpoint once on HALT entry
        # Set when startup position recovery could not establish position truth.
        # Everything that writes the checkpoint reads it: on that path the store
        # is empty by construction, so any write replaces the evidence with zeros.
        self._recovery_halted: bool = False
        self._auto_recovery_pending: bool = False
        self.auto_recovery: Any = None
        self._drift_burst_symbol = ""
        self._mtm_calculator = None
        # See the class-level declarations; only the configured interval needs
        # resolving per instance.
        self._mtm_last_incomplete = None
        self._mtm_last_unpriced = ()
        self._mtm_incomplete_ticks = 0
        self._mtm_last_log_tick = 0
        self._mtm_repeat_ticks = _mtm_repeat_ticks_from_env()
        try:
            from hft_platform.execution.mtm import MarkToMarketCalculator

            lob_engine = getattr(self.md_service, "lob", None)
            if lob_engine is not None:
                self._mtm_calculator = MarkToMarketCalculator(
                    self.position_store,
                    mid_price_fn=getattr(lob_engine, "get_mid_price", lambda s: None),
                    multiplier_fn=self.position_store.metadata.contract_multiplier,
                )
        except Exception as exc:
            logger.warning("MTM calculator init failed", error=str(exc))
        _exit_cfg = (getattr(self.risk_engine, "config", None) or {}).get("loss_exit", {}) or {}
        self._loss_exit = LossExitController(
            protection_ticks=int(_exit_cfg.get("protection_ticks", 5)),
            retry_interval_s=float(_exit_cfg.get("retry_interval_s", 10.0)),
        )

        self.tasks: Dict[str, asyncio.Task[Any]] = {}
        self._recorder_drop_on_full = os.getenv("HFT_RECORDER_DROP_ON_FULL", "1").lower() not in {
            "0",
            "false",
            "no",
            "off",
        }
        self._bootstrap_torn_down = False
        self._task_restart_attempts: Dict[str, int] = {}
        self._task_restart_until_s: Dict[str, float] = {}
        self._task_started_at: Dict[str, float] = {}  # name → monotonic start time
        self._task_restart_base_delay_s = self._env_float("HFT_TASK_RESTART_BACKOFF_S", 1.0, min_value=0.1)
        self._task_restart_max_delay_s = self._env_float("HFT_TASK_RESTART_BACKOFF_MAX_S", 30.0, min_value=0.1)
        self._task_restart_max_attempts = int(os.getenv("HFT_TASK_RESTART_MAX_ATTEMPTS", "10"))
        self._task_healthy_uptime_s = self._env_float("HFT_TASK_HEALTHY_UPTIME_S", 60.0, min_value=5.0)
        self._queue_log_every_s = self._env_float("HFT_SUPERVISOR_QUEUE_LOG_EVERY_S", 30.0, min_value=1.0)
        self._last_queue_log_s = 0.0
        self._recorder_bridge_drops: int = 0
        self._pnl_snapshot_drops: int = 0

        # WU-11: Session hooks (disabled by default)
        self.session_hook_manager = SessionHookManager()

        # WU-17: Structured health endpoint
        self.health_server = HealthServer(system=self)

        # P1 fix: handle for stop_async() task created by synchronous stop().
        # The launcher (main.py) awaits this to prevent loop teardown from
        # cutting recorder drain / final checkpoint / order drain short.
        self._stop_async_task: asyncio.Task[None] | None = None

    async def run(self):
        self.running = True
        self.loop = asyncio.get_running_loop()

        # Bind the engine loop into StormGuard so halt-callback coroutines scheduled
        # from non-asyncio threads (e.g. bootstrap lease-refresh daemon) can be
        # dispatched via run_coroutine_threadsafe instead of get_running_loop()
        # (which raises RuntimeError in a non-loop thread). P0-I4.
        sg = getattr(self, "storm_guard", None)
        if sg is not None and hasattr(sg, "bind_loop"):
            sg.bind_loop(self.loop)
        self._audit_engine_start(sg)

        # Schedule coroutines that build() collected while outside the engine loop.
        # P0-I1: build() runs in __init__ without a running loop, so it cannot call
        # asyncio.get_event_loop() safely on Python 3.12+. Coroutines returned from
        # build() (e.g. config-snapshot writer, alertmanager bridge) are started here.
        self._deferred_tasks: list[asyncio.Task[Any]] = []
        registry = getattr(self, "registry", None)
        for coro in list(getattr(registry, "deferred_tasks", None) or []):
            try:
                self._deferred_tasks.append(self.loop.create_task(coro))
            except Exception as exc:  # noqa: BLE001
                logger.warning("deferred_task_schedule_failed", error=str(exc))

        self._attach_halt_causes()

        # Check for fills lost during startup race (before loop was assigned)
        if self._exec_startup_overflow_lost:
            logger.critical(
                "exec_startup_overflow_halt",
                msg="Fills were LOST during startup race — triggering HALT",
                evicted_count=self._exec_overflow_evicted,
            )
            self.storm_guard.trigger_halt("exec_overflow_startup_race")

        # A latch a restart clears is not a latch. The container runs under
        # ``restart: always``, so this file is the only thing that carries an
        # emergency halt across a boot -- and _supervise() does not read it
        # until every trading service is already running. Read it here instead,
        # before anything can dispatch.
        if kill_switch.is_active():
            try:
                _boot_ks_reason = kill_switch.read_reason()
            except Exception as exc:  # noqa: BLE001 - present but unreadable is still active
                logger.warning("kill_switch_unreadable_at_boot", error=str(exc))
                _boot_ks_reason = "kill_switch_file_present"
            self.storm_guard.trigger_halt(f"KILL_SWITCH_FILE: {_boot_ks_reason}")
            # trigger_halt alone is not a latch: update() derives its target
            # from latency/feed-gap health, so a quiet market de-escalates
            # HALT once the cooldown elapses. The hold is what makes it stick.
            self.storm_guard.set_kill_switch_hold(True)
            logger.critical(
                "Kill switch active at startup - booting into HALT",
                path=kill_switch.kill_switch_path(),
                reason=_boot_ks_reason,
                consequence="feeds and recorder start; no new orders; cancels still allowed",
            )

        # Same reasoning for the daily-loss state and the durable manual
        # latches: both must be in force before anything can dispatch, and a
        # restart must not be what releases them.
        self._restore_daily_loss_state()
        try:
            _boot_latches = manual_latches.active()
        except Exception as exc:  # noqa: BLE001 - an unreadable latch dir is not a release
            logger.critical("manual_latch_dir_unreadable_at_boot", error=str(exc))
            _boot_latches = {"unreadable": str(exc)}
        if _boot_latches:
            logger.critical(
                "Manual latch present at startup - booting into HALT",
                latches=_boot_latches,
                release="hft risk rearm <latch> --reason ...",
            )
        self._apply_manual_latches(_boot_latches)
        _gc_disabled = False

        import signal

        try:
            self.loop.add_signal_handler(signal.SIGHUP, self._on_sighup)
        except (NotImplementedError, OSError):
            pass

        logger.info("System Starting...")
        # Lifecycle boundary, not the trading loop: nothing is trading yet, and
        # `manual_rearm_required=False` on a non-ack transition never reaches the
        # locking store anyway -- only the audit trail. Left synchronous.
        self.evidence_writer.record_transition(
            scope="platform",
            mode="NORMAL",
            reason="system_start",
            manual_rearm_required=False,
        )

        journal: AdmissionJournal | None = None
        try:
            # Keep liveness observable while broker login or recovery blocks.
            self._start_service("health_server", self.health_server.run())

            order_mode = getattr(self, "order_mode", None)
            if order_mode is None:
                order_mode = resolve_order_mode()
                self.order_mode = order_mode
            orders_enabled = order_mode != "disabled"
            MetricsRegistry.get().order_path_enabled.set(1 if orders_enabled else 0)
            auto_recovery_on = orders_enabled and _engage_auto_recovery(self, order_mode)

            # Login order_client (separate Shioaji session for execution).
            # md_client logs in via MarketDataService._connect_sequence(), but
            # order_client needs its own login for contract resolution + callbacks.
            exec_callbacks_since_ns: int | None = None
            startup_deals: list[Any] = []
            fill_backfill_done = False

            def _on_deal(payload: Any) -> None:
                if not fill_backfill_done:
                    startup_deals.append(payload)
                self._on_exec("deal", {"payload": payload})

            if orders_enabled:
                login_ok = False
                try:
                    loop = asyncio.get_running_loop()
                    login_ok = await loop.run_in_executor(None, self.order_client.login)
                except Exception as exc:
                    logger.error("order_client login failed — orders will be unavailable", error=str(exc))

                if login_ok is True:
                    logger.info(
                        "order_client logged in",
                        contracts_ready=getattr(self.order_client, "contracts_ready", "N/A"),
                    )
                    # Kept on the instance so the order-session watchdog can
                    # re-register exactly these after a reconnect. The reconnect
                    # orchestrator restores *quote* callbacks only, so a relogin
                    # that did not do this would leave the session authenticated
                    # and placing orders while every fill went nowhere.
                    self._exec_callbacks = (
                        lambda state, payload: self._on_exec("order", {"state": state, "payload": payload}),
                        _on_deal,
                    )
                    exec_callbacks_since_ns = timebase.now_ns()
                    self.order_client.set_execution_callbacks(
                        on_order=self._exec_callbacks[0],
                        on_deal=self._exec_callbacks[1],
                    )
                else:
                    logger.error("order_client login returned false — orders are unavailable", order_mode=order_mode)
                    if order_mode == "live":
                        logger.critical("live_order_login_failed_startup_blocked")
                        return
            else:
                logger.warning("order_path_disabled_quote_only")

            # Order governance is unnecessary in quote-only mode and can invoke
            # flatten/recovery paths, so keep it outside the quote runtime.
            if orders_enabled and self.session_governor is not None:
                await self.session_governor.start()
                logger.info("SessionGovernor started")

            # Opt-in: start AutonomyMonitor via supervisor (so crashes are detected/restarted)
            if orders_enabled and self.autonomy_monitor is not None:
                self._start_service("autonomy_monitor", self.autonomy_monitor.run())

            # Bug 27 (2026-04-17): start PositionStuckMonitor (alert-only observability).
            if orders_enabled and self.position_stuck_monitor is not None:
                self._start_service("position_stuck_monitor", self.position_stuck_monitor.run())

            # Start Services
            # Recorder MUST start before exec_router to prevent fill recording gaps
            # during startup (fills can arrive as soon as execution callbacks are wired).
            self._start_service("recorder", self.recorder.run())
            # Save bus cursor BEFORE MarketDataService starts publishing events.
            # StrategyRunner will replay from this cursor to avoid missing startup-window events.
            pre_md_cursor = self.bus.cursor
            # recorder_bridge joins the bus later, after awaits, and reads from the start of the ring. Pin the
            # ring for it before md can publish: otherwise the strategy runner's consumption moves the consumed-
            # slot release past the bridge, which would then join behind it and lose the startup events.
            if not (self._md_record_direct and self._fill_record_direct and self._order_record_direct):
                self.bus.reserve_consumer("recorder_bridge", _RECORDER_BRIDGE_START_CURSOR)
            self._start_service("md", self.md_service.run())
            # C3: Position recovery MUST complete before exec_router so that
            # exec_router does not apply startup-window fills on top of a
            # stale position_store only to be overwritten by the broker
            # snapshot. Fills arriving during recover() pile up in
            # raw_exec_queue (bounded, with overflow buffer) and are consumed
            # only after the canonical baseline is loaded.
            if orders_enabled and os.getenv("HFT_STARTUP_RECON_ENABLED", "1") == "1" and self.startup_verifier:
                self._bind_checkpoint_identity()
                self.position_store._recovery_broker_alias = self.registry.broker_id or ""
                try:
                    recovery = await self.startup_verifier.recover(
                        account_id=self.registry.account_id or self.registry.broker_id,
                    )
                    if recovery.halted and not auto_recovery_on:
                        self._on_startup_recovery_halt(
                            reason=f"startup_position_recovery:{recovery.source}",
                            source=recovery.source,
                            mismatches=recovery.mismatches,
                        )
                    elif recovery.halted:
                        logger.warning(
                            "startup_recovery_unresolved_deferred_to_auto_recovery",
                            source=recovery.source,
                            mismatches=recovery.mismatches,
                            consequence="HALT held; the platform's own positions are not known",
                        )
                        if recovery.source not in ("empty", "checkpoint_only"):
                            await self._latch_unproven_recovery(recovery.source, recovery.mismatches)
                    logger.info(
                        "Position recovery complete",
                        source=recovery.source,
                        loaded=recovery.positions_loaded,
                        corrected=recovery.auto_corrected,
                    )
                except Exception as exc:
                    if auto_recovery_on:
                        logger.error(
                            "startup_recovery_failed_deferred_to_auto_recovery",
                            error=str(exc),
                            consequence="HALT held; the platform's own positions are not known",
                        )
                        await self._latch_unproven_recovery("exception", [])
                    else:
                        self._on_startup_recovery_halt(
                            reason="startup_position_recovery_failed",
                            source="exception",
                            mismatches=[],
                            error=str(exc),
                        )

            if (
                orders_enabled
                and os.getenv("HFT_STARTUP_RECON_ENABLED", "1") == "1"
                and self.startup_fill_reconciler is not None
            ):
                try:
                    fill_backfill = await self.startup_fill_reconciler.run(
                        live_since_ns=exec_callbacks_since_ns, live_deals=startup_deals
                    )
                    logger.info(
                        "Startup fill reconciliation complete",
                        broker_fills=fill_backfill.broker_fills,
                        platform_fills=fill_backfill.platform_fills,
                        inserted=fill_backfill.inserted,
                        broker_query_error=fill_backfill.broker_query_error,
                        errors=len(fill_backfill.errors),
                    )
                except Exception as exc:
                    logger.warning("Startup fill reconciliation failed", error=str(exc))
            fill_backfill_done = True
            startup_deals.clear()

            if orders_enabled:
                journal = self._open_journal = _admission_journal(self)
                if journal is not None:
                    await journal.start()
                await _boot_order_token_epoch(self.order_adapter)
                self._start_service("exec_router", self.exec_service.run())
                # CE-M2: start GatewayService when enabled; otherwise start RiskEngine standalone
                if self.gateway_service is not None:
                    self._start_service("gateway", self.gateway_service.run())
                else:
                    self._start_service("risk", self.risk_engine.run())
                self._start_service("order", self.order_adapter.run())
                self._start_service("exec_gateway", self.execution_gateway.run())
                # Started under ``orders_enabled`` with the rest of the order
                # path: with orders disabled there is no order session to keep
                # alive, and a watchdog that relogs in a session nobody uses
                # would spend the account's session allowance for nothing.
                self._start_service("order_session_watchdog", self._order_session_watchdog())
                # The pre-open warmup asks for the same guarded relogin when its
                # probe windows keep failing; it never reaches the broker itself.
                warmup = getattr(self.registry, "order_session_warmup", None)
                if warmup is not None:
                    self._attach_order_session_relogin(warmup)

                # ── Checkpoint Writer (after recovery, before trading) ──
                if self._recovery_halted:
                    logger.critical(
                        "checkpoint_writer_suppressed_after_recovery_halt",
                        consequence="the checkpoint is preserved exactly as recovery found it",
                    )
                elif (
                    os.getenv("HFT_CHECKPOINT_ENABLED", "1") == "1"
                    and self.checkpoint_writer
                    and not self._auto_recovery_pending
                ):
                    self._start_service("checkpoint_writer", self.checkpoint_writer.run())

                self._start_service("recon", self.recon_service.run())
                # Pass saved pre-MD cursor so StrategyRunner replays events published during startup
                self.strategy_runner.set_start_cursor(pre_md_cursor)
                self._start_service("strat", self.strategy_runner.run())
                if (
                    hasattr(self.strategy_runner, "_rejection_queue")
                    and self.strategy_runner._rejection_queue is not None
                ):
                    self._start_service("rejection_consumer", self.strategy_runner._run_rejection_consumer())
                if auto_recovery_on:
                    _start_auto_recovery(self)
            else:
                logger.info("quote_only_service_plane_active", services=["health_server", "recorder", "md"])

            _hotpath = getattr(self, "hotpath_assembly", None)
            if _hotpath is not None:
                _hotpath.start()

            # Start AuditWriter flush tasks (singleton, lazy-created by RiskEngine/StormGuard)
            try:
                from hft_platform.recorder.audit import get_audit_writer

                self._audit_writer = get_audit_writer()
                # P1-a (2026-04-27): wire the recorder's DataWriter so audit
                # rows actually land in ClickHouse. Previously this call was
                # `get_audit_writer()` with no writer arg; AuditWriter._writer
                # stayed None and every batch fell through to the structlog
                # ``audit_fallback`` log path (Bug #19), leaving audit.*
                # tables empty.
                #
                # Companion fix: 20260427_001_audit_schema_alignment.sql
                # rewrites the DDL to match producer payloads — without that
                # migration this wiring would just trade silent fallback for
                # noisy CH write errors.
                _recorder_writer = _audit_persistence_writer_for_recorder(self.recorder)
                if _recorder_writer is not None and hasattr(self._audit_writer, "set_writer"):
                    self._audit_writer.set_writer(_recorder_writer)
                await self._audit_writer.start()
                if getattr(self._audit_writer, "_writer", None) is None:
                    # Recorder writer was unavailable at start time (rare —
                    # implies recorder failed to construct). Keep the warning
                    # so operators still see the degraded mode.
                    logger.warning(
                        "audit_writer_persistence_mode_structlog",
                        message=(
                            "AuditWriter has no ClickHouse writer attached; "
                            "audit rows will be emitted as structlog "
                            "audit_fallback events only (audit.* tables stay empty)."
                        ),
                    )
                else:
                    _audit_persistence = (
                        "wal_first_recorder_queue"
                        if type(_recorder_writer).__name__ == "RecorderQueueAuditWriter"
                        else "clickhouse"
                    )
                    logger.info(
                        "audit_writer_started",
                        persistence=_audit_persistence,
                        writer_type=type(_recorder_writer).__name__,
                    )
                # Inject audit writer into OrderAdapter for order lifecycle logging
                if hasattr(self.order_adapter, "set_audit_writer"):
                    self.order_adapter.set_audit_writer(self._audit_writer)
            except Exception as exc:
                logger.error("AuditWriter start failed — audit trail unavailable", error=str(exc))
                self._audit_writer = None
            if self._md_record_direct and self._fill_record_direct and self._order_record_direct:
                logger.info(
                    "recorder_bridge_skipped",
                    reason="all_direct_recording_enabled",
                )
            else:
                self._start_service("recorder_bridge", self._recorder_bridge())
            if orders_enabled and os.getenv("HFT_PNL_EXPORTER_ENABLED", "1").lower() not in {
                "0",
                "false",
                "no",
                "off",
            }:
                self._start_service("pnl_exporter", self._pnl_snapshot_exporter())

            # WU-11: Session hooks
            if orders_enabled and self.session_hook_manager.enabled:
                self._start_service("session_hooks", self.session_hook_manager.run())

            # Disable GC during active trading (HFT Core Law 1: Allocator Law)
            if os.getenv("HFT_GC_DISABLE_TRADING", "0").strip().lower() in {"1", "true", "yes", "on"}:
                gc.disable()
                _gc_disabled = True
                logger.info("GC disabled for trading session")

            # Start the event-loop stall watchdog before entering the supervisor
            # loop. It runs on a dedicated OS thread and force-exits the process
            # if _supervise() stops beating (loop spin/starvation) past the
            # threshold, so the container restart policy recovers the engine in
            # seconds. Disabled via HFT_LOOP_STALL_KILL_S<=0.
            self._loop_watchdog = LoopStallWatchdog(
                stall_kill_s=self._env_float("HFT_LOOP_STALL_KILL_S", 60.0, 0.0),
                check_interval_s=self._env_float("HFT_LOOP_STALL_CHECK_S", 5.0, 0.1),
                warn_stall_s=self._env_float("HFT_LOOP_STALL_WARN_S", 15.0, 0.0),
            )
            self._loop_watchdog.start()

            # Independent loop-congestion probe. Not in _iter_supervised_services:
            # it is a measurement, and a measurement dying must never HALT the
            # platform. It is cancelled with the rest of self.tasks on shutdown.
            self._start_service("loop_probe", self._probe_event_loop_lag())
            _start_fault_detector(self)

            # Start Monitor/Supervisor Loop
            await self._supervise()

        except asyncio.CancelledError:
            logger.info("System Stopping...")
        finally:
            if _gc_disabled:
                gc.enable()
                logger.info("GC re-enabled after trading session")
            # Use stop_async() for ordered shutdown: bridge → recorder drain → tasks.
            # The sync stop() skips the recorder drain path, risking data loss.
            try:
                await self.stop_async()
            finally:
                if journal is not None:
                    await asyncio.to_thread(journal.close)

    def _bind_checkpoint_identity(self) -> bool:
        """Name the logged-in account in the checkpoint identity, before recovery reads it.

        ``bootstrap.build()`` runs before the broker login, when the client
        knows no account yet, so its identity fell back to the broker id and
        every account shared one (Codex review of B0-B6, 2026-10-24): another
        account's checkpoint restored as this one's. Returns False when the
        account is still unknown; the identity then carries an empty account,
        which no checkpoint written with a known account matches, so recovery
        falls back to the broker snapshot rather than vouch for a stranger's.
        """
        from hft_platform.execution.checkpoint import checkpoint_identity  # noqa: PLC0415

        try:
            account_id = str(getattr(self.order_client, "get_default_account_id", lambda: "")() or "")
        except Exception as exc:  # noqa: BLE001 - an unknown account is handled below
            logger.warning("checkpoint_identity_account_lookup_failed", error=str(exc))
            account_id = ""
        identity = checkpoint_identity(
            broker_id=str(getattr(self.registry, "broker_id", "") or ""),
            account_id=account_id,
            order_mode=os.getenv("HFT_ORDER_MODE", ""),
        )
        for holder in (getattr(self, "checkpoint_writer", None), getattr(self, "startup_verifier", None)):
            if holder is not None:
                holder.identity = identity
        if not account_id:
            logger.critical(
                "checkpoint_identity_account_unknown",
                consequence="no checkpoint stamped with an account is restored; recovery uses the broker snapshot",
            )
            return False
        bind_account = getattr(getattr(self, "auto_recovery", None), "bind_account", None)
        if callable(bind_account):
            bind_account(account_id)
        return True

    def _on_startup_recovery_halt(
        self,
        *,
        reason: str,
        source: str,
        mismatches: list[dict[str, Any]],
        error: str | None = None,
    ) -> None:
        """Refuse to trade when startup recovery could not establish position truth.

        This was a bare ``return`` out of ``run()``. Under the container's
        ``restart: always`` policy that is not fail-closed -- the process exited
        0, Docker read success, restarted, and the second boot found a
        checkpoint the shutdown path had just rewritten from an empty store::

            BEFORE:  halt -> return -> exit 0 -> restart -> trade, mismatch gone
            AFTER:   halt -> latch file + StormGuard HALT, checkpoint untouched

        Observed in production 2026-09-04: boot 1 at 14:06:36Z halted on
        checkpoint -4 vs broker 0, exited 0 at 14:07:53Z, and boot 2 at
        14:08:01Z logged "Position recovery complete, loaded=0" and started
        trading. ``RestartCount`` went 0 -> 1; nothing in the logs said restart.

        Booting on is deliberate. A crash loop would take the feeds, the
        recorder and every metric down with it and leave the operator blind to
        the mismatch that needs resolving, while HALT already blocks new orders
        and still allows cancels. The latch is what makes it survive a restart;
        clearing it is an operator action (``hft risk resume``).
        """
        self._recovery_halted = True
        logger.critical(
            "Position recovery HALT - refusing to trade",
            source=source,
            mismatches=mismatches,
            error=error,
        )
        try:
            path = kill_switch.activate(reason, actor="startup_position_recovery")
            logger.critical("kill_switch_latched_by_startup_recovery", path=path, reason=reason)
        except OSError as exc:
            # The in-memory HALT below still holds for this boot; only the
            # cross-restart latch is lost. Loud, not fatal.
            logger.critical("kill_switch_latch_write_failed", error=str(exc), reason=reason)
        self.storm_guard.trigger_halt(f"STARTUP_POSITION_RECOVERY: {source}")
        # Pinned for the process lifetime, and deliberately not released by
        # ``_supervise`` when the latch file goes away. This process holds an
        # empty position store and has its checkpoint writer suppressed, so
        # resuming it in place would trade with no position truth and persist
        # nothing. Resolving a recovery halt is: fix the checkpoint, clear the
        # latch, restart.
        self.storm_guard.set_kill_switch_hold(True)

    def _leaves_during_halt(self, item: object) -> bool:
        """Whether the HALT drains keep a queued intent, envelope or command.

        A cancel or a FORCE_FLAT stays, and so does an order that only closes, until its deadline.
        """
        intent = getattr(item, "intent", None)
        if intent is None:
            intent = getattr(item, "payload", item)
        if typed_intent_type(intent) in (IntentType.CANCEL, IntentType.FORCE_FLAT):
            return True
        deadline_ns = getattr(item, "deadline_ns", 0)
        if type(deadline_ns) is int and 0 < deadline_ns < time.monotonic_ns():
            return False
        return self.order_adapter.leaves_during_halt(intent) is True

    def _release_halt_drained(self, item: object, reason: str = "HALT_DRAINED") -> None:
        """Tell the owning strategy that a drained intent/command was dropped.

        The HALT drains discard work without telling anyone. A strategy that
        counted the item as in flight (R47's ``_pending_sell``) then holds the
        slot forever: 2026-09-29 two drained reduce-only SELLs left
        ``pending_sell=2`` and ``can_sell`` False for 79 h, until a restart.
        ``side`` is mandatory in the feedback; without it ``on_risk_feedback``
        refuses to release (Bug 9). Only a NEW took a slot. A command also gives back its reservations; a
        repeat of a live order owns nothing, so it gives no feedback.
        """
        # OrderCommand / IntentEnvelope wrap the intent; a typed envelope wraps
        # the typed tuple as ``payload``.
        intent = getattr(item, "intent", None)
        if intent is None:
            intent = getattr(item, "payload", item)
        if isinstance(item, OrderCommand) and self.order_adapter.release_unsent(item, "halt_drained") is False:
            return
        queue = getattr(self.strategy_runner, "_rejection_queue", None)
        if queue is None or typed_intent_type(intent) != IntentType.NEW:
            return
        side = typed_intent_side(intent)
        strategy_id = typed_intent_strategy_id(intent)
        if side is None or not strategy_id:
            logger.warning("halt_drain_feedback_unaddressable", reason=reason, item_type=type(item).__name__)
            return
        try:
            queue.put_nowait(
                RiskFeedback(
                    intent_id=typed_intent_id(intent),
                    strategy_id=strategy_id,
                    symbol=typed_intent_symbol(intent),
                    reason_code=reason,
                    timestamp_ns=timebase.now_ns(),
                    side=Side(side),
                )
            )
        except (asyncio.QueueFull, ValueError):
            logger.warning("halt_drain_feedback_dropped", strategy_id=strategy_id, reason=reason)

    def _halt_status_log_kind(self, now_mono: float, interval_s: float = 60.0) -> str:
        """Decide what this HALT tick should log: ``entry``, ``heartbeat`` or ``""``.

        A HALT is one condition, not one condition per minute. Until 2026-09-09
        every tick past the rate limiter emitted the same field-less line at
        ``error``, so a single four-hour HALT on THESHOW produced 239 of that
        day's 240 error records. That makes every error-rate signal -- an alert,
        a dashboard, or a "no errors in N days" claim -- a measure of how long a
        HALT lasted rather than of how many things went wrong, and it buried the
        one unrelated error of the day (a ``place_order`` timeout) under 239
        copies of a fact already reported by ``StormGuard Transition`` and by
        the ``StormGuardHalt`` alert.

        Announce the episode once at ``error``; keep saying so at ``warning``,
        carrying the age that makes the repetition worth reading.

        Advances the rate-limit state, so call it once per tick.
        """
        if self._halt_episode_start_mono is None:
            self._halt_episode_start_mono = now_mono
            self._halt_log_mono = now_mono
            return "entry"
        if now_mono - self._halt_log_mono >= interval_s:
            self._halt_log_mono = now_mono
            return "heartbeat"
        return ""

    def _write_halt_entry_checkpoint(self) -> None:
        """M5: persist positions once per HALT episode, on entry, not every tick.

        Skipped entirely after a startup recovery halt: that HALT is *caused* by
        the checkpoint, and the store behind this write holds nothing, so the
        write would destroy the record that produced it.
        """
        if self._recovery_halted or self._halt_checkpoint_written:
            return
        if getattr(self, "_auto_recovery_pending", False):
            return
        if self.checkpoint_writer is None:
            return
        self._halt_checkpoint_written = True
        try:
            self.checkpoint_writer.write_checkpoint()
        except Exception:
            logger.exception("halt_checkpoint_write_failed")

    def _write_final_checkpoint(self) -> None:
        """Persist positions on shutdown, unless recovery refused to trust them.

        On the recovery-halt path this is the single most damaging write in the
        system: the store is empty by construction, so it overwrites the very
        checkpoint that refused the boot and the next boot finds nothing left to
        halt on. That is how the 2026-09-04 mismatch was lost.
        """
        if self._recovery_halted:
            logger.critical(
                "final_checkpoint_skipped_after_recovery_halt",
                consequence="checkpoint left exactly as recovery found it",
            )
            return
        if getattr(self, "_auto_recovery_pending", False):
            logger.warning(
                "final_checkpoint_skipped_before_auto_recovery_armed",
                consequence="the store was never confirmed against the broker; the checkpoint is left as found",
            )
            return
        if self.checkpoint_writer is None:
            return
        try:
            self.checkpoint_writer.write_checkpoint()
            logger.info("Final position checkpoint written")
        except Exception as exc:
            logger.warning("Final checkpoint failed", error=str(exc))

    def _start_service(self, name, coro):
        if name in {"exec_router", "exec_gateway"}:
            try:
                from hft_platform.observability.metrics import MetricsRegistry

                metrics = MetricsRegistry.get()
                if name == "exec_router":
                    metrics.execution_router_alive.set(1)
                elif name == "exec_gateway":
                    metrics.execution_gateway_alive.set(1)
            except Exception as _exc:  # noqa: BLE001
                pass
        self.tasks[name] = asyncio.create_task(coro)
        self._task_started_at[name] = timebase.now_s()

    @staticmethod
    def _env_float(name: str, default: float, min_value: float) -> float:
        try:
            value = float(os.getenv(name, str(default)))
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            value = default
        return max(min_value, value)

    def _close_broker_client(self, client_name: str) -> None:
        """Close a broker client with logout if available."""
        client = getattr(self, client_name, None)
        if client is not None and hasattr(client, "close"):
            try:
                client.close(logout=True)
                logger.info("Broker client closed", client=client_name)
            except Exception as exc:
                logger.warning("Broker logout failed", client=client_name, error=str(exc))

    async def _close_quote_feed(self) -> None:
        """Take no more quotes while the recorder drains. This stops local workers only; the logout comes last."""
        close = getattr(getattr(self, "md_client", None), "close", None)
        if close is not None:
            try:
                await asyncio.to_thread(close, logout=False)
            except Exception as exc:
                logger.warning("Quote feed close failed", error=str(exc))

    def _logout_broker_client(self, client_name: str, loop: asyncio.AbstractEventLoop, done: asyncio.Event) -> None:
        self._close_broker_client(client_name)
        try:
            loop.call_soon_threadsafe(done.set)
        except RuntimeError:
            logger.info("broker_logout_ended_after_loop_closed", client=client_name)

    async def _logout_broker_clients(self) -> None:
        """Log every broker client out, each on its own daemon thread, and wait for them.

        Call it last. The SDK's logout can block for good while holding the GIL: no timeout in this process would
        fire, and whatever was still queued behind it would be lost to SIGKILL.

        Overlapping ``stop_async`` calls share the threads, so each client is logged out once. Daemon threads, not
        ``asyncio.to_thread``: the interpreter joins executor threads at exit, so a stuck logout would block it.
        The wait has no limit of its own; the launcher's shutdown budget cancels it.
        """
        if self._logouts is None:
            self._logouts = {cn: asyncio.Event() for cn in ("md_client", "order_client")}
            logger.info("broker_logout_started", clients=list(self._logouts))
            loop = asyncio.get_running_loop()
            for cn, done in self._logouts.items():
                threading.Thread(
                    target=self._logout_broker_client, args=(cn, loop, done), name=f"logout-{cn}", daemon=True
                ).start()
        try:
            await asyncio.gather(*(done.wait() for done in self._logouts.values()))
        except asyncio.CancelledError:
            stuck = [cn for cn, done in self._logouts.items() if not done.is_set()]
            logger.error("broker_logout_unfinished", clients=stuck, consequence="data was already written")
            raise

    def _close_order_broker_pool(self) -> None:
        """Close the order adapter's broker call pool; blocks up to ``_BROKER_POOL_CLOSE_TIMEOUT_NS``.

        Runs after order intake has stopped and before any broker session is logged out, so that a call the
        pool admitted is not cut off by the logout and a call it never started is answered (``BrokerPoolClosed``
        reaches its waiter) instead of dropped. A failure here is logged and never blocks the logout: an
        unclosed pool only costs daemon worker threads, an unclosed session costs a broker login slot.
        Call it off the event loop (``asyncio.to_thread``): the rejected calls are delivered through
        ``loop.call_soon_threadsafe``, which needs the loop free to run them.
        """
        close = getattr(getattr(self, "order_adapter", None), "close_broker_pool", None)
        if close is None:
            return
        try:
            report = close(_BROKER_POOL_CLOSE_TIMEOUT_NS)
        except Exception as exc:
            logger.critical("broker_pool_close_failed", error=str(exc))
            return
        if report.still_running:
            logger.critical(
                "broker_pool_closed_with_calls_still_running",
                rejected=report.rejected,
                still_running=report.still_running,
            )
        else:
            logger.info("broker_pool_closed", rejected=report.rejected)

    def _stop_hotpath_sync(self) -> None:
        """Stop the hot path in order: command consumer, kernel, journal close. Blocking; never raises.

        Runs before the order broker pool closes and before any broker logout, so no hot-path thread can
        outlive the broker session. A thread that does not stop is logged critical.
        """
        assembly = getattr(self, "hotpath_assembly", None)
        if assembly is None:
            return
        try:
            assembly.stop()
        except Exception as exc:
            logger.critical("hotpath_stop_failed", error=str(exc))

    async def _stop_hotpath(self) -> None:
        """Async wrapper of _stop_hotpath_sync: the thread joins run off the event loop."""
        if getattr(self, "hotpath_assembly", None) is None:
            return
        await asyncio.to_thread(self._stop_hotpath_sync)

    async def _settle_and_close_order_broker_pool(self) -> None:
        """Let queued safety dispatches reach the broker pool, then close it off the loop.

        ``drain_and_cancel`` starts the CANCEL and FORCE_FLAT commands it finds as background tasks and returns
        without awaiting them; closing the pool before they submit would refuse the very cancels shutdown
        wants attempted. They are awaited (bounded, not cancelled) first.
        """
        tasks = getattr(getattr(self, "order_adapter", None), "_background_tasks", None) or ()
        pending = [task for task in tuple(tasks) if not task.done()]
        if pending:
            _done, still_pending = await asyncio.wait(pending, timeout=_BROKER_POOL_SETTLE_TIMEOUT_S)
            if still_pending:
                logger.warning("broker_safety_dispatch_unsettled_at_shutdown", count=len(still_pending))
        await asyncio.to_thread(self._close_order_broker_pool)

    def _on_sighup(self) -> None:
        """Handle SIGHUP: reload risk config."""
        logger.info("SIGHUP received - reloading risk config")
        try:
            self.risk_engine.reload_config()
        except Exception as exc:
            logger.error("SIGHUP risk config reload failed", error=str(exc))

    def _sync_drain_recorder(self) -> None:
        """Best-effort synchronous recorder flush when event loop is unavailable.

        Creates a temporary event loop to:
        1. Drain recorder.queue into batchers (items not yet consumed by run loop).
        2. Flush batchers and shut down writer.
        This prevents silent data loss of fills/orders during synchronous stop()
        when the main event loop is not running (INFRA-015).

        P0-I5 (2026-04-24): BEFORE creating the temp loop, stop any background
        ``WALBatchWriter._timer_thread`` that may still be calling
        ``_write_batch_sync`` concurrently. The temp-loop drain path writes to
        the same WAL directory and file-sequence counter — a concurrent timer
        thread would create duplicate/racing files (corrupted renames, shared
        ``itertools.count`` access, cross-thread fsync).
        """
        recorder = getattr(self, "recorder", None)
        if recorder is None:
            return
        # H10: single-path shutdown — if recorder.run()'s finally has
        # already drained+flushed, skip the sync fallback. Double-drive
        # would race on writer/batchers/WALFirstWriter state. Strict
        # ``is True`` so test doubles (MagicMock auto-creates truthy
        # attributes) do not accidentally short-circuit.
        if getattr(recorder, "_shutdown_drained", False) is True:
            logger.info("sync_drain_recorder_skipped_already_drained")
            return

        # P0-I5: stop the WAL batch timer thread BEFORE the temp loop runs so
        # that the temp loop becomes the sole writer to the WAL directory.
        # Walk both possible WAL writer holders (DataWriter-embedded batch
        # writer AND WAL-first writer's embedded batch writer).
        self._stop_wal_batch_timers(recorder)

        recorder.running = False
        try:
            tmp_loop = asyncio.new_event_loop()
            try:
                _timeout = float(os.getenv("HFT_RECORDER_SHUTDOWN_TIMEOUT_S", "60"))

                async def _drain_and_flush() -> None:
                    await recorder._drain_queue_into_batchers()
                    await recorder._shutdown_flush()

                tmp_loop.run_until_complete(asyncio.wait_for(_drain_and_flush(), timeout=_timeout))
                recorder._shutdown_drained = True
                logger.info("Synchronous recorder drain complete")
            except Exception as exc:
                logger.warning("Synchronous recorder drain failed", error=str(exc))
            finally:
                tmp_loop.close()
        except Exception as exc:
            logger.warning("Synchronous recorder drain setup failed", error=str(exc))

    @staticmethod
    def _stop_wal_batch_timers(recorder: Any) -> None:
        """Stop all WALBatchWriter timer threads embedded in the recorder.

        Covers both DataWriter-embedded and WAL-first writer variants. Safe to
        call when writers are absent or already stopped — individual failures
        are logged but do not propagate.
        """
        writer = getattr(recorder, "writer", None)
        wal_batch_writer = getattr(writer, "_wal_batch_writer", None) if writer is not None else None
        if wal_batch_writer is not None and hasattr(wal_batch_writer, "stop"):
            try:
                wal_batch_writer.stop()
            except Exception as exc:  # noqa: BLE001
                logger.warning("wal_batch_writer_stop_failed", error=str(exc))

        wal_first = getattr(recorder, "_wal_first_writer", None)
        if wal_first is not None:
            inner = getattr(wal_first, "_wal", None)
            if inner is not None and hasattr(inner, "stop"):
                try:
                    inner.stop()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("wal_first_batch_writer_stop_failed", error=str(exc))

    def _teardown_bootstrap(self, *, close_clients: bool = True) -> None:
        if self._bootstrap_torn_down:
            return
        self._bootstrap_torn_down = True
        if close_clients:
            for cn in ("md_client", "order_client"):
                self._close_broker_client(cn)
        try:
            self.bootstrapper.teardown()
        except Exception as exc:
            logger.warning("Bootstrap teardown failed", error=str(exc))

    def _attach_order_session_relogin(self, warmup: Any) -> None:
        """Give the pre-open warm-up the guarded relogin, for both reasons it may ask."""
        warmup.on_exhausted = self._reconnect_order_session
        warmup.on_expiring = self._reconnect_order_session

    async def _order_session_watchdog(self):
        """Re-authenticate the order session when it stops answering.

        The order path runs on its own ``ShioajiClientFacade``, built alongside
        but separately from the quote pool. The quote side has a watchdog, a
        forced-relogin path and a reconnect orchestrator; the order side was
        logged in exactly once at startup and never again. On 2026-09-08 that
        session went down and stayed down for 45 hours across zero container
        restarts, with the feed healthy the whole time -- 1,692 orders into the
        dead-letter queue and not one successful placement.

        The loop is only a clock. The decision lives in
        ``_check_order_session_once`` so it can be tested without waiting out
        an interval.
        """
        interval_s = self._env_float("HFT_ORDER_SESSION_CHECK_S", 30.0, 5.0)
        threshold = max(1, int(os.getenv("HFT_ORDER_SESSION_DOWN_THRESHOLD", "3")))
        logger.info("order_session_watchdog_started", interval_s=interval_s, threshold=threshold)
        while self.running:
            await asyncio.sleep(interval_s)
            try:
                await self._check_order_session_once(threshold)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — a watchdog must outlive its own failures
                logger.error("order_session_watchdog_error", error=str(exc))

    async def _check_order_session_once(self, threshold: int) -> str:
        """One health decision for the order session. Returns what it did.

        Driven by order outcomes, deliberately not by
        ``order_client.is_connected()``: that returns ``logged_in and api is
        not None``, and both stayed true for the whole 45-hour outage. The only
        honest signal that this session is dead is that orders keep dying on
        it::

            place_order -> SessionNotEstablished  (x threshold, in a row)
                                |
                                v
                    reconnect(force=False)   <- backoff/cooldown/login-slot
                                |                 guards live inside it
                                v
                    set_execution_callbacks()  <- MUST happen here; the
                                                  reconnect orchestrator
                                                  restores quote callbacks and
                                                  re-subscribes quotes, and
                                                  never touches the order/deal
                                                  pair. Skipping it leaves the
                                                  session authenticated and
                                                  placing orders while every
                                                  fill goes nowhere.
        """
        from hft_platform.observability.metrics import MetricsRegistry  # noqa: PLC0415

        metrics = MetricsRegistry.get()
        adapter = getattr(self, "order_adapter", None)
        if adapter is None:
            return "no_adapter"

        failures = int(getattr(adapter, "consecutive_session_errors", 0))
        metrics.order_session_down.set(1 if failures >= threshold else 0)
        if failures < threshold:
            return "healthy"

        return await self._reconnect_order_session("order_session_not_established", failures)

    async def _reconnect_order_session(self, reason: str, failures: int = 0) -> str:
        """Relogin the order session through the guarded ``reconnect`` path.

        Shared by the watchdog (orders kept dying) and the pre-open warmup
        (its probe windows kept failing, ``OrderSessionWarmup.on_exhausted``).
        Returns what it did.
        """
        from hft_platform.observability.metrics import MetricsRegistry  # noqa: PLC0415

        metrics = MetricsRegistry.get()
        reconnect = getattr(self.order_client, "reconnect", None)
        if reconnect is None:
            # A broker facade with no reconnect (sim/no-op clients). Say so
            # every interval rather than looping silently: an order session
            # nobody can revive is worth a log line.
            logger.error("order_session_down_but_client_cannot_reconnect", consecutive_session_errors=failures)
            return "cannot_reconnect"

        logger.warning("order_session_reconnect_attempt", reason=reason, consecutive_session_errors=failures)
        loop = asyncio.get_running_loop()
        # force=False on purpose: the orchestrator's cooldown, backoff and
        # process-wide login slot are what stop a persistently dead session
        # from becoming a relogin storm that burns the account's session
        # allowance and earns everything a 451.
        ok = await loop.run_in_executor(
            None,
            lambda: reconnect(reason=reason, force=False),
        )
        if not ok:
            metrics.order_session_reconnect_total.labels(result="fail").inc()
            logger.warning("order_session_reconnect_failed_or_gated")
            return "reconnect_failed"

        callbacks = getattr(self, "_exec_callbacks", None)
        if callbacks is None:
            # Reconnected but the fill path cannot be restored. Trading on
            # would be worse than not trading: orders would fill and the
            # platform would never hear about it.
            metrics.order_session_reconnect_total.labels(result="no_callbacks").inc()
            logger.critical("order_session_reconnected_without_execution_callbacks")
            return "no_callbacks"

        self.order_client.set_execution_callbacks(on_order=callbacks[0], on_deal=callbacks[1])
        reset = getattr(getattr(self, "order_adapter", None), "reset_session_errors", None)
        if reset is not None:
            reset()
        metrics.order_session_reconnect_total.labels(result="ok").inc()
        metrics.order_session_down.set(0)
        logger.info("order_session_reconnected", previous_consecutive_errors=failures)
        return "reconnected"

    async def _pnl_snapshot_exporter(self):
        """Periodically dump position state to hft.pnl_snapshots via recorder."""
        interval_s = float(os.getenv("HFT_PNL_SNAPSHOT_INTERVAL_S", "60"))
        logger.info("PnL snapshot exporter started", interval_s=interval_s)
        while self.running:
            await asyncio.sleep(interval_s)
            try:
                now_ns = timebase.now_ns()
                total_pnl = self.position_store.total_pnl
                peak_equity = self.position_store._peak_equity_scaled
                drawdown_pct = self.position_store.get_drawdown_pct()
                positions_snap = self.position_store.snapshot_open_positions()
                for pos in positions_snap.values():
                    row = {
                        "snapshot_ts": now_ns,
                        "account_id": pos.account_id,
                        "strategy_id": pos.strategy_id,
                        "symbol": pos.symbol,
                        "net_qty": pos.net_qty,
                        "avg_price_scaled": pos.avg_price_scaled,
                        "realized_pnl_scaled": pos.realized_pnl_scaled,
                        "fees_scaled": pos.fees_scaled,
                        "total_pnl_scaled": total_pnl,
                        "peak_equity_scaled": peak_equity,
                        "drawdown_pct": drawdown_pct,
                    }
                    try:
                        self.recorder_queue.put_nowait({"topic": "pnl_snapshots", "data": row})
                    except asyncio.QueueFull:
                        self._pnl_snapshot_drops += 1
                        if self._pnl_snapshot_drops % 10 == 1:
                            logger.warning(
                                "pnl_snapshot_queue_full",
                                drops=self._pnl_snapshot_drops,
                            )
            except Exception:
                logger.warning("PnL snapshot export failed", exc_info=True)

    def _iter_supervised_services(self) -> list[tuple[str, str, Any]]:
        position_stuck_monitor = getattr(self, "position_stuck_monitor", None)
        services: list[tuple[str, str, Any]] = [
            ("md", "MarketDataService", self.md_service.run),
            ("recorder", "RecorderService", self.recorder.run),
            *(
                [("recorder_bridge", "RecorderBridge", self._recorder_bridge)]
                if not (self._md_record_direct and self._fill_record_direct and self._order_record_direct)
                else []
            ),
        ]
        if getattr(self, "order_mode", "sim") != "disabled":
            services.extend(
                (
                    ("exec_router", "ExecutionRouter", self.exec_service.run),
                    ("order", "OrderAdapter", self.order_adapter.run),
                    ("exec_gateway", "ExecutionGateway", self.execution_gateway.run),
                    ("recon", "ReconciliationService", self.recon_service.run),
                    ("strat", "StrategyRunner", self.strategy_runner.run),
                    ("pnl_exporter", "PnLSnapshotExporter", self._pnl_snapshot_exporter),
                    # Supervised like the rest of the order path. A recovery
                    # loop that dies quietly leaves exactly the state it exists
                    # to prevent: a dead order session nobody re-authenticates.
                    ("order_session_watchdog", "OrderSessionWatchdog", self._order_session_watchdog),
                )
            )
            if self.gateway_service is not None:
                services.append(("gateway", "GatewayService", self.gateway_service.run))
            else:
                services.append(("risk", "RiskEngine", self.risk_engine.run))
            if self.autonomy_monitor is not None:
                services.append(("autonomy_monitor", "AutonomyMonitor", self.autonomy_monitor.run))
            if position_stuck_monitor is not None:
                services.append(("position_stuck_monitor", "PositionStuckMonitor", position_stuck_monitor.run))
        return services

    def _reset_restart_backoff_if_healthy(self, name: str, task: asyncio.Task[Any] | None) -> None:
        if task and not task.done():
            started_at = self._task_started_at.get(name)
            if started_at is not None and (timebase.now_s() - started_at) >= self._task_healthy_uptime_s:
                self._task_restart_attempts.pop(name, None)
                self._task_restart_until_s.pop(name, None)
                self._task_started_at.pop(name, None)

    async def graceful_reset(self, *, reason: str = "operator_manual") -> dict[str, str]:
        """Reset recovery state without full system restart.

        Clears checkpoint, pending recovery positions, DLQ, HALT residue, and
        REDUCE_ONLY state. The system stays running but starts from a clean
        slate for recovery-related state.

        Returns a dict of {component: status} for operator visibility.
        """
        results: dict[str, str] = {}
        if getattr(self.storm_guard, "position_conflict", False) is True:
            logger.error("graceful_reset_refused_during_position_conflict", reason=reason)
            return {"refused": "positions disagree with the broker; the platform's record of them is evidence"}

        # 1. Clear checkpoint file
        if self.checkpoint_writer is not None:
            path = getattr(self.checkpoint_writer, "_path", None)
            if path and os.path.exists(path):
                os.unlink(path)
                results["checkpoint"] = f"deleted: {path}"
                logger.info("graceful_reset: checkpoint cleared", path=path)
            else:
                results["checkpoint"] = "no file"
        else:
            results["checkpoint"] = "no writer"

        # 2. Clear pending recovery positions in PositionStore
        recovery = getattr(self.position_store, "_recovery_positions", None)
        if recovery is not None:
            count = len(recovery)
            recovery.clear()
            results["recovery_positions"] = f"cleared {count} entries"
            logger.info("graceful_reset: recovery positions cleared", count=count)
        else:
            results["recovery_positions"] = "no recovery state"

        # 3. Clear DLQ state
        try:
            from hft_platform.execution.fill_dlq import get_orphaned_fill_dlq

            dlq = get_orphaned_fill_dlq()
            drained = dlq.drain()
            held = dlq.pending_reconciliation_count
            results["fill_dlq"] = f"drained {len(drained)} entries"
            results["fill_dlq_held"] = f"{held} held for reconciliation"
            logger.info("graceful_reset: fill DLQ drained", count=len(drained), held=held)
        except Exception as exc:
            results["fill_dlq"] = f"error: {exc}"

        # 4. Reset StormGuard to NORMAL (if in HALT from reconciliation)
        if self.storm_guard.state >= StormGuardState.STORM:
            old_state = self.storm_guard.state.name
            self.storm_guard.waive_recovery_cooldowns()
            # Force de-escalation on next update cycle
            self.storm_guard.update(latency_us=0, feed_gap_s=0.0)
            results["storm_guard"] = f"reset from {old_state} to {self.storm_guard.state.name}"
            logger.info("graceful_reset: storm_guard reset", old=old_state, new=self.storm_guard.state.name)
        else:
            results["storm_guard"] = "already NORMAL"

        # 5. Exit REDUCE_ONLY if active
        if self.platform_degrade_controller.reduce_only_active:
            await self.platform_degrade_controller.exit_reduce_only_async(reason=reason)
            results["reduce_only"] = "exited"
            logger.info("graceful_reset: REDUCE_ONLY exited", reason=reason)
        else:
            results["reduce_only"] = "not active"

        # 6. Reset reconciliation state
        if self.recon_service is not None:
            self.recon_service._halt_triggered = False
            self.recon_service._consecutive_failures = 0
            self.recon_service._broker_zero_streak = 0
            self.recon_service._noncritical_drift_streak = 0
            results["reconciliation"] = "state reset"
            logger.info("graceful_reset: reconciliation state reset")
        else:
            results["reconciliation"] = "no service"

        logger.warning("graceful_reset_completed", reason=reason, results=results)
        return results

    def _try_restart_service(
        self,
        name: str,
        component: str,
        coro_factory: Any,
        *,
        count_attempt: bool = True,
    ) -> None:
        """Restart a supervised service task.

        Args:
            count_attempt: whether this restart consumes the crash-recovery
                budget (``HFT_TASK_RESTART_MAX_ATTEMPTS``). ``True`` for a task
                that died; ``False`` for a controlled restart of a task that
                exited cleanly because the supervisor stopped it. The budget
                exists to stop a crash loop, and spending it on normal control
                flow means a real crash later has no restarts left. Production
                2026-08-21: a HALT that oscillated 25 times drove ``order`` to
                ``attempt=10 max_attempts=10`` and then latched a HALT reading
                "Service order crash-loop: 10 restarts exceeded max" -- with
                nothing having crashed.
        """
        now_s = timebase.now_s()
        allowed_at = self._task_restart_until_s.get(name, 0.0)
        if now_s < allowed_at:
            return
        if not count_attempt:
            logger.info(
                "Restarting service task (uncounted)",
                task=name,
                component=component,
                reason="controlled_restart",
            )
            self._start_service(name, coro_factory())
            self._task_started_at[name] = timebase.now_s()
            return
        attempt = self._task_restart_attempts.get(name, 0) + 1

        # INFRA-018: Prevent infinite crash-loop restart oscillation.
        if attempt > self._task_restart_max_attempts:
            logger.critical(
                "Service exceeded max restart attempts — permanently stopped",
                task=name,
                component=component,
                attempts=attempt - 1,
                max_attempts=self._task_restart_max_attempts,
            )
            # Trigger permanent HALT so trading stops cleanly.
            sg = getattr(self, "storm_guard", None)
            if sg is not None:
                sg.trigger_halt(f"Service {name} crash-loop: {attempt - 1} restarts exceeded max")
            return

        delay_s = min(self._task_restart_base_delay_s * (2 ** (attempt - 1)), self._task_restart_max_delay_s)
        self._task_restart_attempts[name] = attempt
        self._task_restart_until_s[name] = now_s + delay_s
        logger.warning(
            "Restarting service task",
            task=name,
            component=component,
            attempt=attempt,
            max_attempts=self._task_restart_max_attempts,
            next_retry_after_s=round(delay_s, 2),
        )
        self._start_service(name, coro_factory())
        self._task_started_at[name] = timebase.now_s()

    async def _update_platform_degrade_state(self) -> None:
        """One supervisor tick of the control plane.

        Async because everything under it that touches the safety document does
        so through a shared ``flock``: the decisions stay on the loop, the reads
        and writes do not. See ``StrategyHealthGovernor.quarantine_async``.
        """
        state = await asyncio.to_thread(self._read_rearm_state)
        controller = getattr(self, "platform_degrade_controller", None)
        inputs = getattr(self, "platform_degrade_inputs", None)
        # Read the live reasons BEFORE the re-arm is consumed. The re-arm has to
        # re-apply them in memory before it suspends, or clearing here and
        # re-checking below leaves allow_open() true across the audit write --
        # a fail-open during exactly the condition reduce-only contains.
        reasons = inputs.reduce_only_reasons() if inputs is not None else []
        await self._consume_platform_rearm_request_async(state, reasons)
        await self._consume_strategy_rearm_requests(state)
        # After the re-arm, deliberately: if an operator has both a re-arm
        # and a quarantine pending for the same strategy, the tick must end
        # quarantined. Stopping is the fail-closed direction.
        await self._consume_strategy_quarantine_requests()
        if controller is None or inputs is None:
            return
        for reason in reasons:
            await controller.enter_reduce_only_async(reason=reason)
        await controller.check_auto_recovery_async(
            current_reasons=reasons,
            now_ns=timebase.now_ns(),
        )

    def _read_rearm_state(self) -> dict | None:
        """Load runtime_state.json once per tick for both re-arm consumers.

        Split out so adding the strategy-scope consumer below does not add a
        second file read to every supervisor tick.
        """
        gate = getattr(self, "manual_rearm_gate", None)
        if gate is None:
            return None
        try:
            return gate.snapshot()
        except Exception as exc:
            logger.warning("manual_rearm_state_read_failed", error=str(exc))
            return None

    def _retire_rearm_request(self, request: Any) -> bool:
        """Delete one request, reporting failure instead of raising.

        ``consume`` is one ``unlink``, but a read-only remount, a permission
        change or a transient filesystem error makes it throw -- and nothing
        between here and ``HFTSystem.run()`` catches it, so the supervisor would
        die. The request survives the restart, so the next boot dies the same
        way: a crash loop out of a control-plane housekeeping step.

        Returning False leaves the quarantine latched and the request in place
        for the next tick, which is the fail-closed direction.
        """
        try:
            rearm_requests.consume(request)
        except Exception as exc:  # noqa: BLE001 - a failed delete must not stop supervision
            logger.error(
                "strategy_rearm_request_delete_failed",
                strategy_id=getattr(request, "strategy_id", None),
                request_id=getattr(request, "request_id", None),
                error=str(exc),
            )
            return False
        return True

    def _retire_quarantine_request(self, request: Any) -> bool:
        """Delete one quarantine request, reporting failure instead of raising.

        Same contract as :meth:`_retire_rearm_request`: an ``unlink`` that
        throws must not kill the supervisor, because the request survives the
        restart and the next boot would die the same way.

        The fail-closed direction differs, though, and that is why this is not
        shared with the re-arm helper. There, a failed delete leaves the
        strategy quarantined. Here it leaves the request on disk to be applied
        again next tick -- which is harmless, because quarantining an already
        quarantined strategy is a no-op.
        """
        try:
            quarantine_requests.consume(request)
        except Exception as exc:  # noqa: BLE001 - a failed delete must not stop supervision
            logger.error(
                "strategy_quarantine_request_delete_failed",
                strategy_id=getattr(request, "strategy_id", None),
                request_id=getattr(request, "request_id", None),
                error=str(exc),
            )
            return False
        return True

    async def _consume_strategy_quarantine_requests(self) -> None:
        """Apply operator quarantine requests to the live governor.

        The inverse of :meth:`_consume_strategy_rearm_requests`, and it did not
        exist. ``StrategyHealthGovernor.quarantine_async`` had no
        operator-reachable caller, and the config lever an operator would reach
        for instead -- ``enabled: false`` in ``config/live/strategies.yaml`` --
        makes the engine refuse to start while the loop binds that strategy
        (``config/loader.py:_assert_strategy_enabled``). Measured 2026-09-03:
        that attempt crash-looped the engine, RestartCount 0 -> 10. Stopping the
        platform's only strategy required stopping the engine.

        Unlike a re-arm, a quarantine request carries no token -- it creates the
        latch rather than releasing a named one -- so staleness is bounded by a
        TTL instead. An expired request is retired unapplied and logged.
        """
        runner = getattr(self, "strategy_runner", None)
        governor = getattr(runner, "strategy_governor", None)
        if governor is None:
            return
        gate = getattr(self, "manual_rearm_gate", None)
        if gate is None:
            return
        try:
            requests = await asyncio.to_thread(quarantine_requests.pending, gate.state_path.parent)
        except Exception as exc:  # noqa: BLE001 - a scan failure must not stop supervision
            logger.warning("strategy_quarantine_request_scan_failed", error=str(exc))
            return
        for request in requests:
            if quarantine_requests.is_expired(request):
                if not await asyncio.to_thread(self._retire_quarantine_request, request):
                    continue
                logger.warning(
                    "strategy_quarantine_request_expired",
                    strategy_id=request.strategy_id,
                    request_id=request.request_id,
                    requested_at_ns=request.requested_at_ns,
                    consequence="retired unapplied; reissue if the strategy should still stop",
                )
                continue
            if governor.quarantine_token(request.strategy_id) is not None:
                # Already latched. Retire the request rather than re-latching:
                # a second quarantine would mint a new token and orphan any
                # re-arm request the operator has already written against the
                # current one.
                if not await asyncio.to_thread(self._retire_quarantine_request, request):
                    continue
                logger.warning(
                    "strategy_quarantine_request_already_quarantined",
                    strategy_id=request.strategy_id,
                    request_id=request.request_id,
                )
                continue
            # Apply BEFORE consuming, the opposite of the re-arm path and for
            # the same reason: fail closed. If the process dies between the two
            # the request is reapplied next boot, and re-quarantining is a
            # no-op. Consuming first would risk losing the stop entirely.
            try:
                await governor.quarantine_async(request.strategy_id, reason=request.reason)
            except Exception as exc:  # noqa: BLE001 - one bad request must not stop the rest
                logger.error(
                    "strategy_quarantine_request_failed",
                    strategy_id=request.strategy_id,
                    request_id=request.request_id,
                    error=str(exc),
                )
                continue
            await asyncio.to_thread(self._retire_quarantine_request, request)
            logger.warning(
                "strategy_quarantine_applied_from_operator_request",
                strategy_id=request.strategy_id,
                request_id=request.request_id,
                reason=request.reason,
            )

    async def _consume_strategy_rearm_requests(self, state: dict | None = None) -> None:
        """Apply operator re-arm requests to the live governor.

        Without this the strategy re-arm is a **write-only loop**. The quarantine
        that gates dispatch is ``StrategyHealthGovernor._quarantined``, an
        in-memory dict; the CLI only wrote to disk, and nothing read it back --
        ``StrategyHealthGovernor.rearm`` had no production caller at all. The
        command reported success and changed nothing, leaving an engine restart
        as the only real remedy. Measured on THESHOW: ``R47_MAKER_TMF`` was
        quarantined at 2026-08-23T14:18:20Z by a single rejected intent and
        emitted no alpha decision for 46 h, paging the whole time.

        Requests arrive as write-once files, each naming the ``quarantine_token``
        it authorizes. This runs entirely on the event loop and entirely in
        memory: listing an empty directory is one ``scandir``, and matching a
        token against the live dict is microseconds. Nothing here needs a worker,
        a deadline, a lock, or a consumed-id watermark -- a request is consumed
        by deleting it, so a replay is impossible because the request is gone.

        ``state`` is the supervisor's single shared read of the safety document.
        It is used to converge on latches another engine may have persisted
        after this one booted, before any request is applied.
        """
        runner = getattr(self, "strategy_runner", None)
        governor = getattr(runner, "strategy_governor", None)
        if governor is None:
            return
        gate = getattr(self, "manual_rearm_gate", None)
        if gate is None:
            return
        if state:
            # Converge before consuming: a request in this same tick must be
            # able to clear a latch adopted a few lines above it.
            try:
                governor.reconcile_persisted_quarantines(state)
            except Exception as exc:
                # A document this tick cannot parse must not stop supervision --
                # the boot path is where an unreadable safety document fails
                # closed. Here it means one tick adopts nothing.
                logger.warning("strategy_quarantine_reconcile_failed", error=str(exc))
        try:
            requests = await asyncio.to_thread(rearm_requests.pending, gate.state_path.parent)
        except Exception as exc:
            logger.warning("strategy_rearm_request_scan_failed", error=str(exc))
            return
        for request in requests:
            if not governor.owns_token(request.quarantine_token):
                # Another engine's quarantine. The directory is shared state and
                # the session-ownership preflight is advisory, so two engines can
                # be scanning it; retiring this would unlink an authorization the
                # other engine has not seen yet and the operator would never learn
                # it was destroyed. Not ours to judge, not ours to delete.
                # Lazily, because this method is also exercised against an
                # ``HFTSystem.__new__`` rig that never runs ``__init__``.
                seen = getattr(self, "_foreign_rearm_request_ids", None)
                if seen is None:
                    seen = self._foreign_rearm_request_ids = set()
                if request.request_id not in seen:
                    seen.add(request.request_id)
                    logger.warning(
                        "strategy_rearm_request_foreign_token",
                        strategy_id=request.strategy_id,
                        request_id=request.request_id,
                        authorized_token=request.quarantine_token,
                        consequence="left in place for the engine that minted the token",
                    )
                continue
            live_token = governor.quarantine_token(request.strategy_id)
            if live_token is None:
                # No live quarantine, and after this branch that no longer
                # includes "the engine restarted". It used to: the comment here
                # said a strategy quarantine does not survive a restart, which
                # is the exact defect ``restore_persisted_quarantines`` removes,
                # and leaving it would tell the next reader that retiring a
                # request across a restart is normal. It is not. A restored
                # latch keeps its persisted token, so a request written before
                # the restart still matches and is still applied.
                #
                # What reaches here now: an operator or an earlier request in
                # this same tick cleared the latch, the request names a strategy
                # that was never quarantined, or the pre-restart durable write
                # failed so there was no latch on disk to restore. Retire it so
                # it cannot linger and cannot apply to some future quarantine.
                if not await asyncio.to_thread(self._retire_rearm_request, request):
                    continue
                logger.warning(
                    "strategy_rearm_request_retired_no_live_quarantine",
                    strategy_id=request.strategy_id,
                    request_id=request.request_id,
                )
                continue
            if live_token != request.quarantine_token:
                # Authorizes a different quarantine instance than the live one.
                # Retire it: the operator must look at the current failure.
                if not await asyncio.to_thread(self._retire_rearm_request, request):
                    continue
                logger.warning(
                    "strategy_rearm_request_superseded",
                    strategy_id=request.strategy_id,
                    request_id=request.request_id,
                    authorized_token=request.quarantine_token,
                    live_token=live_token,
                )
                continue
            # Consume before applying. If the process dies between the two, the
            # strategy stays quarantined and the operator reissues -- the
            # fail-closed direction. Consuming after could replay the request.
            # A consume that *fails* must not be followed by the re-arm either,
            # for the same reason: the request would still be on disk to replay.
            if not await asyncio.to_thread(self._retire_rearm_request, request):
                continue
            if await governor.rearm_async(
                request.strategy_id,
                expected_token=request.quarantine_token,
                request_id=request.request_id,
            ):
                logger.warning(
                    "strategy_rearm_applied_from_operator_request",
                    strategy_id=request.strategy_id,
                    request_id=request.request_id,
                    quarantine_token=request.quarantine_token,
                )

    def _platform_rearm_is_due(self, state: Any) -> bool:
        """Whether this tick should force-clear platform reduce-only.

        Shared by the sync and async consumers so the request-sequence bookkeeping
        (``_last_platform_rearm_request_seen``) cannot drift between them: an
        operator request must be consumed exactly once whichever path sees it.
        """
        gate = getattr(self, "manual_rearm_gate", None)
        controller = getattr(self, "platform_degrade_controller", None)
        if gate is None or controller is None:
            return False
        if not state:
            return False

        platform = state.get("platform")
        if not isinstance(platform, dict):
            return False
        try:
            requested_at = float(platform.get("rearm_requested_at") or 0.0)
        except (TypeError, ValueError):
            requested_at = 0.0

        last_seen = float(getattr(self, "_last_platform_rearm_request_seen", 0.0))
        if requested_at <= last_seen:
            return False
        self._last_platform_rearm_request_seen = requested_at

        if bool(platform.get("manual_rearm_required")):
            return False
        return bool(getattr(controller, "reduce_only_active", False))

    def _consume_platform_rearm_request(self, state: Any = _STATE_NOT_SUPPLIED) -> None:
        """Synchronous consumer, for callers that are not on the event loop."""
        if state is _STATE_NOT_SUPPLIED:
            state = self._read_rearm_state()
        if self._platform_rearm_is_due(state):
            self.platform_degrade_controller.force_clear(reason="manual_rearm_gate")

    async def _consume_platform_rearm_request_async(
        self,
        state: Any = _STATE_NOT_SUPPLIED,
        current_reasons: "list[str] | tuple[str, ...]" = (),
    ) -> None:
        """The supervisor's consumer: decide on the loop, persist off it.

        ``force_clear`` reaches ``exit_reduce_only`` and ``record_transition``,
        which take the shared ``flock`` (polled with ``time.sleep``, two-second
        deadline) and fsync twice. This was the one un-awaited call left on
        ``_update_platform_degrade_state``, and it sat on the manual path -- the
        stall landed exactly when an operator was restoring permissions.
        """
        if state is _STATE_NOT_SUPPLIED:
            state = await asyncio.to_thread(self._read_rearm_state)
        if self._platform_rearm_is_due(state):
            await self.platform_degrade_controller.force_clear_async(
                reason="manual_rearm_gate", current_reasons=current_reasons
            )

    async def _supervise(self):
        """
        Active Supervisor Loop.
        1. Monitors StormGuard triggers (Latency, Gaps).
        2. Monitors Service Health (Crashes).
        """
        from hft_platform.observability.metrics import MetricsRegistry

        metrics = MetricsRegistry.get()

        loop = asyncio.get_running_loop()
        interval_s = 1.0
        last_tick = loop.time()
        _heartbeat_path = os.getenv("HFT_HEARTBEAT_PATH", DEFAULT_HEARTBEAT_PATH)
        _heartbeat_interval_ticks = int(os.getenv("HFT_HEARTBEAT_INTERVAL_S", "30"))
        _heartbeat_tick = 0

        # Fail LOUD if the file-heartbeat path is not writable. On THESHOW
        # (2026-06-15) this write failed silently for 18h (bind-mounted dir owned
        # by root, container ran as uid 1000), disabling the external watchdog.
        # The in-process LoopStallWatchdog is the primary net now, but surface
        # the misconfiguration so the external watchdog can be relied on too.
        _hb_ok, _hb_reason = heartbeat_writable(_heartbeat_path)
        if not _hb_ok:
            logger.critical(
                "heartbeat_path_not_writable",
                path=_heartbeat_path,
                reason=_hb_reason,
                hint=(
                    "external heartbeat watchdog is disabled; chown the heartbeat dir "
                    "to the container uid or set HFT_HEARTBEAT_PATH to a writable path"
                ),
            )

        # Drain young objects every tick: batching ten seconds of allocations
        # creates a larger indivisible pause. Explicit overrides stay supported.
        _gc_gen0_interval = max(1, int(os.getenv("HFT_GC_GEN0_INTERVAL_TICKS", "1")))
        _gc_gen0_tick = 0
        _gc_enabled = os.getenv("HFT_GC_DISABLE_TRADING", "0").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        _gc_gen0_enabled = _gc_enabled and os.getenv("HFT_GC_GEN0_PERIODIC", "1").strip().lower() not in {
            "0",
            "false",
            "no",
            "off",
        }
        # Periodic gen-2 GC: reclaim long-lived cyclic refs (structlog, asyncio internals).
        #
        # The default used to be 300 ticks (~5 min), justified by "typically
        # <10 ms". Production disproved that. Measured on THESHOW across 107
        # consecutive runs via the ``gc_gen2_periodic`` log below: the pause is
        # ~40 ms with the feed idle and **100-116 ms during a live session** —
        # it scales with the live object graph, not with uptime — while 105 of
        # those 107 runs reclaimed *zero* objects (111 in total). At 5 min that
        # was ~12 hard event-loop stalls per hour, against 18.5 measured probe
        # excursions above 50 ms per hour — so this is the largest identified
        # contributor to the tail, roughly two thirds of it, not all of it.
        #
        # ``gc.collect()`` holds the GIL, so an executor cannot remove the stall.
        # Retain full old-generation reclamation even if young GC is switched
        # off. Do not freeze the mutable startup graph: orphaned frozen cycles
        # would survive these hourly collections forever. Re-freezing runtime
        # survivors would progressively hide more cycles; unfreezing restores
        # the full-heap pause. Gen1 cannot replace a full collection either.
        _gc_gen2_interval = max(60, int(os.getenv("HFT_GC_GEN2_INTERVAL_TICKS", "3600")))
        _gc_gen2_tick = 0
        _gc_histograms = (
            {generation: metrics.pipeline_latency_ns.labels(stage=f"gc_gen{generation}") for generation in (0, 2)}
            if _gc_enabled
            else {}
        )  # Bind children at zero before the loop; no series is created by a collection.

        while self.running:
            await asyncio.sleep(interval_s)  # 1Hz Tick
            now_tick = loop.time()
            # This spans the WHOLE tick period (sleep + the body below), so it is
            # loop congestion PLUS this loop's own work — not "event loop lag"
            # despite the metric name. Kept unrenamed because dashboards and
            # alerts query it; ``event_loop_probe_lag_ms`` (an idle probe task)
            # and ``supervisor_tick_duration_ms`` (recorded at the bottom of this
            # body) split it into its two halves and should sum back to it.
            lag_s = max(0.0, now_tick - last_tick - interval_s)
            metrics.event_loop_lag_ms.set(lag_s * 1000.0)
            last_tick = now_tick

            # Liveness beat for the stall watchdog. Recorded first thing each
            # tick: if the loop later spins/blocks, beats stop and the watchdog
            # thread force-exits the process so the container restarts it.
            # ``getattr`` guard mirrors the shutdown paths below: partially
            # constructed instances (tests build via ``__new__``) never set it.
            _watchdog = getattr(self, "_loop_watchdog", None)
            if _watchdog is not None:
                _watchdog.beat()

            # A. Update StormGuard with real metrics
            # INFRA-007: Each computation is isolated so StormGuard.update()
            # always runs even if individual inputs fail.

            # 1. Get feed gap from market data service
            feed_gap_s = 0.0
            try:
                feed_gap_s = self._get_max_feed_gap_s(self.md_service)
            except Exception as e:
                logger.warning("StormGuard feed_gap computation failed", error=str(e))

            # 2. Mark-to-market into the daily-loss validator. PnL goes there
            # and only there: StormGuard reads platform health, and the day's
            # net change is the one definition of a loss (B4a, 2026-10-23).
            if self._mtm_calculator is not None:
                try:
                    # snapshot() rather than total_unrealized_pnl(): the bare
                    # total reports 0 both for a flat book and for a book where
                    # nothing could be priced, and the daily stop is allowed to
                    # lift only on the former.
                    mtm = self._mtm_calculator.snapshot()
                    self._log_mtm_completeness(mtm)
                    self.risk_engine.update_unrealized_pnl(int(mtm.total_scaled), complete=mtm.complete)
                except Exception as e:
                    # Was a bare ``pass``. A mark-to-market that fails every
                    # tick also starves the daily-loss reset, and silence made
                    # that indistinguishable from a healthy engine.
                    logger.warning("daily-loss mark-to-market update failed", error=str(e))

            # The daily-loss reset boundary ticks regardless of the block above:
            # it is what releases a latched daily-loss HALT, and the MtM read
            # can fail for reasons that have nothing to do with the calendar.
            try:
                self.risk_engine.roll_daily_loss_boundary()
            except Exception as e:
                logger.warning("daily loss boundary roll failed", error=str(e))

            # 2a. Durable manual latches and the persisted daily-loss state.
            try:
                await self._sync_manual_latches()
            except Exception as e:
                logger.error("manual latch sync failed", error=str(e), exc_info=True)

            # 2b. Close positions a latched stop, a per-position loss limit,
            # an expiring contract or an operator's ``hft ops flatten`` would
            # otherwise leave open (risk/loss_exit.py).
            try:
                await self._sync_operator_flatten()
            except Exception as e:
                logger.error("operator flatten sync failed", error=str(e), exc_info=True)
            try:
                self._run_loss_exit()
            except Exception as e:
                logger.error("loss exit failed", error=str(e), exc_info=True)

            # 3. Latency input for StormGuard.
            latency_us = self._stormguard_latency_us(lag_s)

            # 3b. Inform StormGuard of session state
            try:
                if self.session_governor is not None:
                    from hft_platform.ops.session_governor import SessionPhase

                    _ACTIVE_PHASES = frozenset(
                        {
                            SessionPhase.PRE_OPEN,
                            SessionPhase.OPEN,
                            SessionPhase.CLOSE_ONLY,
                            SessionPhase.FORCE_FLAT,
                        }
                    )
                    gate = getattr(self.session_governor, "track_gate", None)
                    if gate is not None:
                        phases = gate.track_phases
                        any_open = any(p in _ACTIVE_PHASES for p in phases.values())
                        self.storm_guard.set_session_active(any_open)
            except Exception as e:
                logger.warning("StormGuard session state update failed", error=str(e))

            # 4. ALWAYS call StormGuard.update() with whatever data we have.
            try:
                self.storm_guard.update(
                    latency_us=latency_us,
                    feed_gap_s=feed_gap_s,
                )
            except Exception as e:
                logger.warning("StormGuard update call failed", error=str(e))

            # 4b. Update StormGuard with LOB-derived drift-burst toxicity.
            #
            # The detector holds ONE instrument's return window, so it has to be
            # fed one instrument. This used to take whatever came first out of
            # ``lob_engine.books`` — a plain dict that evicts on TTL, so "first"
            # silently rotated between contracts and the drift t-statistic ended
            # up measuring the price gap between them (observed: the same
            # detector logging spreads of 3.75 and 48.45 points). The reference
            # symbol is now latched and only re-picked when it goes away.
            try:
                if hasattr(self.storm_guard, "update_with_lob"):
                    lob_engine = getattr(self.md_service, "lob", None)
                    if lob_engine is not None:
                        book = self._drift_burst_book(lob_engine)
                        if book is not None:
                            self.storm_guard.update_with_lob(
                                mid_price_x2=book.mid_price_x2,
                                spread_scaled=book.spread,
                                imbalance=book.imbalance,
                                ts=timebase.now_ns(),
                                symbol=getattr(self, "_drift_burst_symbol", ""),
                            )
            except Exception as e:
                logger.warning("StormGuard LOB drift-burst update failed", error=str(e))

            # 5. Update per-symbol feed gap metrics
            try:
                feed_gap_metric = getattr(metrics, "feed_gap_by_symbol_seconds", None)
                if feed_gap_metric is not None:
                    self._publish_feed_gaps(metrics, feed_gap_metric)
            except Exception as e:
                logger.warning("StormGuard per-symbol metrics failed", error=str(e))

            # 6. Update per-connection pool metrics (if QuoteConnectionPool)
            _update_pool_metrics = getattr(self.md_client, "update_metrics", None)
            if _update_pool_metrics is not None:
                try:
                    _update_pool_metrics()
                except Exception as e:
                    # QuoteConnectionPool.update_metrics() already counts and
                    # logs its own failures (hft_quote_pool_metrics_*_total),
                    # so reaching here means the pool object itself is broken.
                    # Still non-fatal, but it must not be invisible: these
                    # gauges are the only per-facade liveness signal there is.
                    logger.warning("pool_metrics_update_failed", error=str(e))

            # Kill-switch file check (async to avoid blocking event loop)
            # active_path also checks the pre-.state legacy location.
            loop = asyncio.get_running_loop()
            kill_switch_path = await loop.run_in_executor(None, kill_switch.active_path)
            if kill_switch_path is not None:
                if self.storm_guard.state != StormGuardState.HALT:
                    try:
                        _ks_reason = await loop.run_in_executor(None, _read_kill_switch_reason, kill_switch_path)
                    except Exception:
                        _ks_reason = "kill_switch_file_present"
                    self.storm_guard.trigger_halt(f"KILL_SWITCH_FILE: {_ks_reason}")
                    logger.critical("Kill switch file detected", path=kill_switch_path, reason=_ks_reason)
                # Every tick, not just on entry: the hold is what stops HALT
                # de-escalating out from under a latch that is still present.
                self.storm_guard.set_kill_switch_hold(True)
                # Every tick too: a /stop written over a recovery latch changes
                # who may close the book.
                self._kill_switch_actor = await loop.run_in_executor(None, _read_kill_switch_actor, kill_switch_path)
            elif not self._recovery_halted:
                # The file is the operator's authority, so removing it releases
                # the hold and HALT de-escalates through the normal cooldown.
                # A startup recovery halt is the one case that does not: see
                # ``_on_startup_recovery_halt``.
                self.storm_guard.set_kill_switch_hold(False)
                self._kill_switch_actor = ""
            else:
                self._kill_switch_actor = ""
                # Startup recovery pin: the hold is already True for the process
                # lifetime and the file may be gone. Re-assert it so the exported
                # gauge is rewritten every tick; a first write that failed would
                # otherwise leave it at 0 while the hold is still set.
                self.storm_guard.set_kill_switch_hold(True)

            await self._sync_halt_causes()

            t_gateway = self.tasks.get("exec_gateway")
            # Check Health for all critical services
            for name, component, coro_factory in self._iter_supervised_services():
                task = self.tasks.get(name)
                if task is None:
                    continue
                self._reset_restart_backoff_if_healthy(name, task)
                if not task.done():
                    continue
                try:
                    exc = task.exception()
                except asyncio.CancelledError:
                    continue
                if exc is None and not self.running:
                    continue
                if exc is None and name in ("order", "exec_gateway") and self.storm_guard.state == StormGuardState.HALT:
                    continue
                # I2-C1: HALT-stopped services should restart when HALT de-escalates,
                # not trigger a new HALT. Detect by: no exception + running + non-HALT.
                if exc is None and name in ("order", "exec_gateway") and self.storm_guard.state != StormGuardState.HALT:
                    logger.info("Restarting service after HALT de-escalation", task=name)
                    _svc = self.order_adapter if name == "order" else self.execution_gateway
                    self._set_service_running(_svc, True)
                    if self.running:
                        # count_attempt=False: this task exited cleanly because
                        # HALT stopped it. Bringing it back is normal control
                        # flow, not crash recovery, and must not spend the
                        # crash-loop budget.
                        self._try_restart_service(name, component, coro_factory, count_attempt=False)
                    continue
                # Detect immediate failures: task died within 2s of creation.
                # Apply extra backoff penalty to avoid rapid retry budget burn.
                _started = self._task_started_at.get(name)
                _immediate_fail = _started is not None and (timebase.now_s() - _started) < 2.0
                if _immediate_fail:
                    cur = self._task_restart_attempts.get(name, 0)
                    self._task_restart_attempts[name] = cur + 1  # extra penalty
                logger.critical(
                    "Critical service task stopped",
                    task=name,
                    component=component,
                    error=str(exc) if exc else "task_exited_without_exception",
                    immediate_fail=_immediate_fail,
                )
                self.storm_guard.trigger_halt(f"Critical Component Crash: {component}")
                if self.running:
                    self._try_restart_service(name, component, coro_factory)

            # Update Metrics — offload blocking psutil calls off the event loop
            await loop.run_in_executor(None, metrics.update_system_metrics)
            # Per-facade health check (QuoteConnectionPool isolation).
            # Outside a session, facade feed gaps are expected and a reconnect
            # can never close them, so the pool suppresses *scheduling* while
            # still running the FSM — degraded/recovered transitions stay
            # visible. Suppression is decided inside the pool from
            # MarketCalendar (QuoteConnectionPool.reconnect_allowed), not from
            # the HFT_RECONNECT_HOURS wall-clock window this used to gate on:
            # that window's night leg ran to 05:05 against an 05:00 close and
            # produced a 5-minute relogin storm, while its day leg stopped at
            # 13:35 and left the last 10 minutes of the day session unchecked.
            client = getattr(self.md_service, "client", None)
            if client is not None and hasattr(client, "check_facade_health"):
                client.check_facade_health()
            if metrics:
                exec_task = self.tasks.get("exec_router")
                gateway_task = self.tasks.get("exec_gateway")
                metrics.execution_router_alive.set(1 if exec_task and not exec_task.done() else 0)
                metrics.execution_gateway_alive.set(1 if gateway_task and not gateway_task.done() else 0)
                metrics.queue_depth.labels(queue="raw").set(self.raw_queue.qsize())
                metrics.queue_depth.labels(queue="raw_exec").set(self.raw_exec_queue.qsize())
                metrics.queue_depth.labels(queue="recorder").set(self.recorder_queue.qsize())
                metrics.queue_depth.labels(queue="risk").set(self.risk_queue.qsize())
                metrics.queue_depth.labels(queue="order").set(self.order_queue.qsize())
                if self.intent_channel is not None:
                    depth = getattr(self.intent_channel, "qsize", lambda: 0)()
                    metrics.queue_depth.labels(queue="gateway_intent").set(depth)
                _api_q = getattr(self.order_adapter, "_api_queue", None)
                if _api_q is not None:
                    metrics.queue_depth.labels(queue="gateway_api").set(_api_q.qsize())
            now_s = timebase.now_s()
            if now_s - self._last_queue_log_s >= self._queue_log_every_s:
                self._last_queue_log_s = now_s
                _gateway_intent_depth = (
                    getattr(self.intent_channel, "qsize", lambda: 0)() if self.intent_channel is not None else None
                )
                _log_kwargs: dict = dict(
                    raw=self.raw_queue.qsize(),
                    rec=self.recorder_queue.qsize(),
                    risk=self.risk_queue.qsize(),
                    order=self.order_queue.qsize(),
                    raw_exec=self.raw_exec_queue.qsize(),
                )
                if _gateway_intent_depth is not None:
                    _log_kwargs["gateway_intent"] = _gateway_intent_depth
                _api_q_log = getattr(self.order_adapter, "_api_queue", None)
                if _api_q_log is not None:
                    _log_kwargs["gateway_api"] = _api_q_log.qsize()
                logger.info("Queues", **_log_kwargs)

            await self._update_platform_degrade_state()

            # Periodic stale symbol eviction for FeatureEngine (rate-limited internally)
            _fe = getattr(getattr(self, "md_service", None), "feature_engine", None)
            if _fe is not None:
                try:
                    _fe.evict_stale_symbols()
                except Exception:  # noqa: BLE001
                    pass

            # Periodic TTL sweep for live_orders (rate-limited internally)
            _oa = getattr(self, "order_adapter", None)
            if _oa is not None:
                try:
                    await _oa.sweep_stale_live_orders()
                except Exception:  # noqa: BLE001
                    pass
                # Bug D (2026-04-20): release strategy pending counters for
                # phantoms past TTL — prevents R47 indefinite freeze when broker
                # never sends fill/cancel callback for a phantom.
                try:
                    await _oa.release_stale_phantom_pendings()
                except Exception:  # noqa: BLE001
                    pass

            now = timebase.now_s()
            t_router = self.tasks.get("exec_router")
            if t_router and not t_router.done():
                metrics.execution_router_heartbeat_ts.set(now)
            if t_gateway and not t_gateway.done():
                metrics.execution_gateway_heartbeat_ts.set(now)

            # File-based heartbeat for watchdog monitoring (every ~30s)
            _heartbeat_tick += 1
            if _heartbeat_tick >= _heartbeat_interval_ticks:
                _heartbeat_tick = 0
                write_heartbeat(_heartbeat_path)

            # Check StormGuard State - CRITICAL: Block orders when HALT
            if self.storm_guard.state == StormGuardState.HALT:
                _now_mono = time.monotonic()
                _halt_started_mono = self._halt_episode_start_mono
                _halt_log_kind = self._halt_status_log_kind(_now_mono)
                if _halt_log_kind == "entry":
                    logger.error(
                        "System HALTED by StormGuard - blocking orders",
                        reason=self.storm_guard.state_reason,
                    )
                elif _halt_log_kind == "heartbeat" and _halt_started_mono is not None:
                    logger.warning(
                        "System still HALTED by StormGuard - blocking orders",
                        reason=self.storm_guard.state_reason,
                        halted_for_s=round(_now_mono - _halt_started_mono, 1),
                    )
                # Defense-in-depth: propagate HALT to gateway policy FIRST so the
                # gateway rejects new intents while we drain queues below.
                if self.gateway_service is not None:
                    self.gateway_service.set_halt()
                self._write_halt_entry_checkpoint()
                # Drain risk queue — preserve safety orders
                risk_drained = 0
                _requeue: list = []
                while not self.risk_queue.empty():
                    try:
                        item = self.risk_queue.get_nowait()
                        self.risk_queue.task_done()
                        if self._leaves_during_halt(item):
                            _requeue.append(item)
                        else:
                            risk_drained += 1
                            self._release_halt_drained(item)
                    except asyncio.QueueEmpty:
                        break
                for item in _requeue:
                    try:
                        self.risk_queue.put_nowait(item)
                    except asyncio.QueueFull:
                        logger.critical(
                            "risk_queue_full_safety_intent_lost",
                            strategy_id=getattr(item, "strategy_id", "?"),
                            intent_type=str(getattr(item, "intent_type", "?")),
                        )
                        try:
                            from hft_platform.observability.metrics import MetricsRegistry

                            MetricsRegistry.get().halt_drain_safety_intent_lost_total.inc()
                        except Exception as exc:
                            logger.warning("halt_drain_metric_inc_failed", error=str(exc))
                if risk_drained > 0:
                    logger.warning("Drained blocked intents from risk_queue during HALT", count=risk_drained)
                # Drain intent_channel (gateway mode) — same safety filter
                if self.intent_channel is not None and hasattr(self.intent_channel, "drain_nowait"):
                    _ic_drained = 0
                    _ic_requeue: list = []
                    _all_envelopes = self.intent_channel.drain_nowait()
                    for envelope in _all_envelopes:
                        if self._leaves_during_halt(envelope):
                            _ic_requeue.append(envelope)
                        else:
                            _ic_drained += 1
                            self._release_halt_drained(envelope)
                    # Re-inject safety envelopes via the internal queue (envelope already wrapped)
                    for envelope in _ic_requeue:
                        try:
                            self.intent_channel._queue.put_nowait(envelope)
                        except asyncio.QueueFull:
                            logger.critical(
                                "intent_channel_full_safety_intent_lost",
                                strategy_id=self.intent_channel.envelope_strategy_id(envelope),
                            )
                    if _ic_drained > 0:
                        logger.warning(
                            "Drained blocked intents from intent_channel during HALT",
                            count=_ic_drained,
                        )
                # Drain order queue — preserve safety commands
                drained_count = 0
                _cmd_requeue: list = []
                while not self.order_queue.empty():
                    try:
                        cmd = self.order_queue.get_nowait()
                        self.order_queue.task_done()
                        if self._leaves_during_halt(cmd):
                            _cmd_requeue.append(cmd)
                        else:
                            drained_count += 1
                            self._release_halt_drained(cmd)
                    except asyncio.QueueEmpty:
                        break
                # Safety cmds dispatched directly — execute() handles running=False
                # via _dispatch_to_api(), bypassing the stopped _api_worker queue.
                for cmd in _cmd_requeue:
                    try:
                        _task = asyncio.create_task(self.order_adapter.execute(cmd))
                        _task.add_done_callback(_log_safety_dispatch_error)
                        # Anchor task to prevent GC before completion
                        _bg = getattr(self.order_adapter, "_background_tasks", None)
                        if _bg is not None:
                            _bg.add(_task)
                            _task.add_done_callback(_bg.discard)
                        logger.info(
                            "halt_drain_safety_cmd_dispatched",
                            cmd_id=getattr(cmd, "cmd_id", "?"),
                            intent_type=str(getattr(getattr(cmd, "intent", None), "intent_type", "?")),
                        )
                    except Exception as exc:
                        logger.critical(
                            "halt_drain_safety_cmd_dispatch_failed",
                            cmd_id=getattr(cmd, "cmd_id", "?"),
                            error=str(exc),
                        )
                if drained_count > 0:
                    logger.warning("Drained blocked orders during HALT", count=drained_count)
                # Signal order adapter to stop processing
                self._set_service_running(self.order_adapter, False)
                # H6: Cancel in-flight orders already dispatched to broker
                try:
                    _drain_task = asyncio.create_task(self.order_adapter.drain_and_cancel(keep_halt_closes=True))
                    _bg = getattr(self.order_adapter, "_background_tasks", None)
                    if _bg is not None:
                        _bg.add(_drain_task)
                        _drain_task.add_done_callback(_bg.discard)
                except Exception as exc:
                    logger.warning("In-flight order cancellation failed during HALT", error=str(exc))
            else:
                # Fix H5: Recover GatewayPolicy from sticky HALT when StormGuard
                # de-escalates. set_normal() is idempotent, safe to call repeatedly.
                if self.gateway_service is not None:
                    self.gateway_service.set_normal()
                # Fix P2-4: Re-enable OrderAdapter after HALT recovery.
                # During HALT we set order_adapter.running=False (line 712);
                # without this, the adapter stays stopped after de-escalation.
                self._set_service_running(self.order_adapter, True)
                # Reset HALT log/checkpoint rate-limiting for next HALT episode.
                self._halt_checkpoint_written = False
                self._halt_episode_start_mono = None

            # At most one collection per tick: gen2 already includes gen0/1.
            # Never stack a young scan immediately before a full scan.
            _gc_generation = -1
            if _gc_enabled:
                _gc_gen2_tick += 1
                if _gc_gen2_tick >= _gc_gen2_interval:
                    _gc_gen2_tick = 0
                    _gc_generation = 2
            if _gc_gen0_enabled:
                _gc_gen0_tick += 1
                if _gc_gen0_tick >= _gc_gen0_interval:
                    _gc_gen0_tick = 0
                    if _gc_generation != 2:
                        _gc_generation = 0
            if _gc_generation >= 0:
                _gc_start_ns = time.perf_counter_ns()
                _gc_collected = gc.collect(_gc_generation)
                _gc_duration_ns = time.perf_counter_ns() - _gc_start_ns
                _gc_histograms[_gc_generation].observe(_gc_duration_ns)
                _gc_log = logger.info if _gc_duration_ns > 5_000_000 or _gc_collected > 100 else logger.debug
                _gc_log(
                    f"gc_gen{_gc_generation}_periodic",
                    collected=_gc_collected,
                    duration_ms=round(_gc_duration_ns / 1_000_000, 3),
                )

            # Last statement of the tick body: how long this loop's own work
            # took. Everything above ran between ``now_tick`` and here, so the
            # remainder of ``event_loop_lag_ms`` is congestion this loop did not
            # cause. Attributing the 1 ms budget needs both numbers.
            _tick_hist = getattr(metrics, "supervisor_tick_duration_ms", None)
            if _tick_hist is not None:
                _tick_hist.observe((loop.time() - now_tick) * 1000.0)

    def _stormguard_latency_us(self, lag_s: float) -> int:
        """Return the loop-congestion value StormGuard should evaluate.

        This used to be ``lag_s * 1e6`` -- ``event_loop_lag_ms``, which spans
        the supervisor's whole tick period and therefore includes this loop's
        own work. Measured on THESHOW over 22 h (2026-08-22) the supervisor's
        body was **89.3%** of that composite (``supervisor_tick_duration_ms``
        mean 4.93 ms against ``event_loop_probe_lag_ms`` mean 0.59 ms), so the
        breaker was armed on a number that mostly measured the supervisor
        timing itself.

        The idle probe reports only time the loop was unavailable to *any*
        callback, which is what the breaker is about. Peak rather than mean,
        because one blocked interval is the event of interest, and drained so a
        spike is evaluated exactly once instead of holding the breaker up after
        the loop has recovered.

        Falls back to the old composite while the probe has produced no samples
        at all -- not started, or disabled. A risk breaker must not be handed a
        confident zero by an input that simply is not running.
        """
        samples = self._loop_probe_samples
        # Drained, not accumulated. The probe is started by _start_service and
        # deliberately left out of _iter_supervised_services, so it can die
        # without HALTing anything -- and a dead probe's peak is 0.0, which a
        # latency breaker reads as a perfectly healthy loop. A cumulative count
        # would keep selecting this branch forever after the first sample and
        # hand StormGuard that confident zero. Draining means a window with no
        # new samples falls back to the supervisor's own signal: noisier, but
        # alive.
        self._loop_probe_samples = 0
        if samples > 0:
            peak_ms = self._loop_probe_peak_ms
            self._loop_probe_peak_ms = 0.0
            return int(peak_ms * 1_000.0)
        return int(lag_s * 1_000_000)

    async def _probe_event_loop_lag(self):
        """Measure event-loop congestion with a task that does nothing else.

        The supervisor's ``event_loop_lag_ms`` cannot separate "the loop was
        busy" from "this tick did a lot of work", because it times its own
        period. This probe sleeps for a fixed short interval and records the
        overshoot, so every millisecond it reports is time the loop was
        unavailable to *any* callback — including the hot path.
        """
        from hft_platform.observability.metrics import MetricsRegistry

        metrics = MetricsRegistry.get()
        hist = getattr(metrics, "event_loop_probe_lag_ms", None)
        loop = asyncio.get_running_loop()
        interval_s = self._env_float("HFT_LOOP_PROBE_INTERVAL_S", 0.1, 0.01)
        last = loop.time()
        while self.running:
            await asyncio.sleep(interval_s)
            now = loop.time()
            overshoot_ms = max(0.0, (now - last - interval_s) * 1000.0)
            last = now
            if hist is not None:
                hist.observe(overshoot_ms)
            # Peak since the supervisor last drained it: this is StormGuard's
            # loop-lag input. Kept here rather than read back off the histogram
            # because a Prometheus histogram cannot report a max.
            if overshoot_ms > self._loop_probe_peak_ms:
                self._loop_probe_peak_ms = overshoot_ms
            self._loop_probe_samples += 1

    async def stop_async(self):
        """Async stop with proper task cleanup."""
        self.running = False
        _stop_fault_detector(self)
        # Stop the stall watchdog first so an intentional, possibly slow
        # shutdown drain below is never mistaken for a loop stall and killed.
        _watchdog = getattr(self, "_loop_watchdog", None)
        if _watchdog is not None:
            _watchdog.stop()
        self.md_service.running = False
        self.exec_service.running = False
        self.risk_engine.running = False
        self.recon_service.running = False
        _recovery = getattr(self, "auto_recovery", None)
        if _recovery is not None:
            _recovery.stop()

        # Drain RingBufferBus before stopping StrategyRunner consumer so that
        # events already published but not yet processed are not lost.
        _drain_timeout_ms = int(os.getenv("HFT_BUS_DRAIN_TIMEOUT_MS", "500"))
        _drain_timeout_s = _drain_timeout_ms / 1000.0
        _bus = getattr(self, "bus", None)
        _sr = getattr(self, "strategy_runner", None)
        if _bus is not None and _sr is not None and hasattr(_sr, "drain_to_cursor"):
            _target_cursor = getattr(_bus, "cursor", -1)
            if _target_cursor >= 0:
                try:
                    _drained, _skipped = await asyncio.wait_for(
                        _sr.drain_to_cursor(_target_cursor, _drain_timeout_s),
                        timeout=_drain_timeout_s + 0.1,
                    )
                    if _skipped > 0:
                        logger.warning(
                            "Bus drain timeout: events skipped",
                            drained=_drained,
                            skipped=_skipped,
                            timeout_ms=_drain_timeout_ms,
                        )
                    else:
                        logger.info(
                            "Bus drain complete",
                            drained=_drained,
                            timeout_ms=_drain_timeout_ms,
                        )
                except asyncio.TimeoutError:
                    logger.warning(
                        "Bus drain outer timeout during shutdown",
                        timeout_ms=_drain_timeout_ms,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Bus drain failed during shutdown", error=str(exc))

        self.strategy_runner.running = False
        self.execution_gateway.stop()  # Clean shutdown
        self.session_hook_manager.stop()
        self.health_server.stop()

        # Stop gateway service gracefully before task cancellation so its
        # finally block (dedup.persist()) runs while the event loop is live.
        if getattr(self, "gateway_service", None) is not None:
            self.gateway_service.running = False

        # I2-C2: Drain remaining fills from exec queue before order cancellation
        try:
            drained = await asyncio.wait_for(self.exec_service.stop(), timeout=3.0)
            if drained:
                logger.info("ExecutionRouter shutdown drain", fills_drained=drained)
        except asyncio.TimeoutError:
            logger.warning("ExecutionRouter drain timeout during shutdown")
        except Exception as exc:
            logger.warning("ExecutionRouter drain failed", error=str(exc))

        await self._save_daily_loss_state_at_stop()

        # Persist fill dedup window for restart-safe exactly-once fills
        try:
            # Let any checkpoint already queued on the executor finish first, so
            # the final synchronous write is not contending with it for the
            # persist lock while the loop is on its way down.
            await self.exec_service.flush_fill_dedup()
            await asyncio.to_thread(self.exec_service.persist_fill_dedup)
        except Exception as exc:
            logger.warning("fill_dedup_persist_failed_shutdown", error=str(exc))

        # Persist orphaned fill DLQ so orphaned fills survive restart
        try:
            from hft_platform.execution.fill_dlq import get_orphaned_fill_dlq

            _fill_dlq = get_orphaned_fill_dlq()
            _fill_dlq.persist()
            if _fill_dlq.last_unrecovered:
                logger.critical("fill_dlq_fills_without_durable_copy_at_shutdown", count=_fill_dlq.last_unrecovered)
        except Exception as exc:
            logger.warning("fill_dlq_persist_failed_shutdown", error=str(exc))

        await self._stop_hotpath()

        # H1: Drain in-flight orders and checkpoint positions before shutdown
        try:
            await asyncio.wait_for(self.order_adapter.drain_and_cancel(), timeout=10.0)
        except asyncio.TimeoutError:
            logger.warning("Order drain timeout during shutdown")
        except Exception as exc:
            logger.warning("Order drain failed during shutdown", error=str(exc))

        try:
            await self._settle_and_close_order_broker_pool()
        except Exception as exc:
            logger.warning("broker_pool_close_failed_shutdown", error=str(exc))

        # Persist order_id_map for restart-safe strategy resolution
        try:
            # Let any checkpoint already queued on the executor finish first,
            # so the final synchronous write is not contending with it for the
            # persist lock while the loop is on its way down.
            await self.order_adapter.flush_order_id_map()
            self.order_adapter.persist_order_id_map()
        except Exception as exc:
            logger.warning("order_id_map_persist_failed_shutdown", error=str(exc))

        self._write_final_checkpoint()

        # Stop AuditWriter flush tasks and drain remaining rows
        _aw = getattr(self, "_audit_writer", None)
        if _aw is not None:
            try:
                await _aw.stop()
                logger.info("AuditWriter stopped")
            except Exception as exc:
                logger.warning("AuditWriter stop failed", error=str(exc))

        await self._close_quote_feed()

        # Phase 1: Cancel recorder_bridge first so it stops enqueuing into recorder_queue.
        bridge_task = self.tasks.get("recorder_bridge")
        if bridge_task and not bridge_task.done():
            bridge_task.cancel()
            try:
                await asyncio.wait_for(bridge_task, timeout=2.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
            except Exception as e:
                logger.error("recorder_bridge cleanup error", error=str(e))

        # Phase 2: Now signal recorder to drain remaining queue items and stop.
        if hasattr(self, "recorder") and self.recorder is not None:
            self.recorder.running = False
            # It may be waiting on an empty queue: an empty item wakes it, a full queue needs none.
            recorder_queue = getattr(self, "recorder_queue", None)
            if recorder_queue is not None and not recorder_queue.full():
                recorder_queue.put_nowait(None)

        # Phase 2b: Wait for recorder to finish its shutdown flush.
        # The recorder has its own 60s flush timeout (HFT_RECORDER_SHUTDOWN_TIMEOUT_S).
        # We allow it slightly more to account for the drain phase before flush.
        recorder_task = self.tasks.get("recorder")
        if recorder_task and not recorder_task.done():
            _recorder_timeout = float(os.getenv("HFT_RECORDER_SHUTDOWN_TIMEOUT_S", "60")) + 5.0
            try:
                await asyncio.wait_for(recorder_task, timeout=_recorder_timeout)
                logger.info("Recorder shutdown complete")
            except asyncio.TimeoutError:
                logger.warning("Recorder shutdown timeout, cancelling", timeout_s=_recorder_timeout)
                recorder_task.cancel()
                try:
                    await asyncio.wait_for(recorder_task, timeout=2.0)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.warning("Recorder shutdown error", error=str(exc))

        # Phase 3: Cancel and await all remaining tasks.
        for name, task in list(self.tasks.items()):
            if name in ("recorder_bridge", "recorder"):
                continue  # Already handled above
            if task and not task.done():
                task.cancel()
                try:
                    await asyncio.wait_for(task, timeout=2.0)
                except asyncio.TimeoutError:
                    logger.warning("Task cleanup timeout", task=name)
                except asyncio.CancelledError:
                    pass  # Expected
                except Exception as e:
                    logger.error("Task cleanup error", task=name, error=str(e))

        self.tasks.clear()

        # Opt-in: stop AutonomyMonitor first (it reacts to states, stop before governor)
        if self.autonomy_monitor is not None:
            try:
                await self.autonomy_monitor.stop()
            except Exception as exc:
                logger.warning("AutonomyMonitor stop failed", error=str(exc))

        # Opt-in: stop SessionGovernor after autonomy monitor
        if self.session_governor is not None:
            try:
                await self.session_governor.stop()
            except Exception as exc:
                logger.warning("SessionGovernor stop failed", error=str(exc))

        # Shutdown boundary; see the note at system_start. Left synchronous.
        self.evidence_writer.record_transition(
            scope="platform",
            mode="CLOSED",
            reason="system_stop",
            manual_rearm_required=False,
        )
        from hft_platform.diagnostics.trace import stop_trace_sampler

        if not await stop_trace_sampler():
            logger.error("decision_trace_shutdown_incomplete")
        logger.info("System stopped and tasks cleaned up")

        if self._open_journal is not None:
            try:
                await asyncio.to_thread(self._open_journal.close)
            except Exception as exc:
                logger.error("admission_journal_close_failed_shutdown", error=str(exc))

        await self._logout_broker_clients()
        self._teardown_bootstrap(close_clients=False)

    def stop(self):
        """Synchronous stop (schedules async cleanup if loop is running)."""
        self.running = False
        _stop_fault_detector(self)
        _watchdog = getattr(self, "_loop_watchdog", None)
        if _watchdog is not None:
            _watchdog.stop()
        self.md_service.running = False
        self.exec_service.running = False
        self.risk_engine.running = False
        self.recon_service.running = False
        self.strategy_runner.running = False
        # NOTE: Do NOT set recorder.running=False here. The recorder must stay
        # alive until _recorder_bridge (and any direct-write producers) have
        # stopped enqueuing. The async shutdown path (_async_stop / _cleanup_tasks)
        # cancels the bridge first, THEN signals the recorder to drain.
        self.execution_gateway.stop()  # Clean shutdown
        self.session_hook_manager.stop()
        self.health_server.stop()

        # Stop gateway service gracefully before broker logout/task cancellation
        # so its finally block (dedup.persist()) can complete.
        if getattr(self, "gateway_service", None) is not None:
            self.gateway_service.running = False

        # Schedule async cleanup if event loop is available.
        # H13: When the loop is running, defer broker close and bootstrap
        # teardown to stop_async() so recorder can drain first.
        # P1 fix: track the detached task on ``self._stop_async_task`` so the
        # launcher (main.py) can await it before the loop is torn down — fixes
        # fire-and-forget pattern where recorder drain / final checkpoint /
        # order drain were cut short by ``asyncio.run`` loop teardown.
        loop = getattr(self, "loop", None)
        if loop is not None and loop.is_running():
            self._stop_async_task = asyncio.create_task(self.stop_async())
        else:
            # Synchronous fallback: event loop not running.
            # Flush recorder data before teardown to prevent silent data loss
            # (INFRA-015). Use a temporary event loop for async drain.
            self._sync_drain_recorder()
            self._stop_hotpath_sync()
            self._close_order_broker_pool()
            for cn in ("md_client", "order_client"):
                self._close_broker_client(cn)
            self._teardown_bootstrap()
            self.evidence_writer.record_transition(
                scope="platform",
                mode="CLOSED",
                reason="system_stop",
                manual_rearm_required=False,
            )

    async def _cleanup_tasks(self):
        """Cancel and await all running tasks."""
        for name, task in list(self.tasks.items()):
            if task and not task.done():
                task.cancel()
                try:
                    await asyncio.wait_for(task, timeout=2.0)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass
                except Exception as e:
                    logger.error("Task cleanup error", task=name, error=str(e))
        self.tasks.clear()
        self._teardown_bootstrap()

    def _persist_lost_exec_event(self, event) -> None:
        """Best-effort persist of exec events that would otherwise be lost.

        Appends serialized event to `.state/exec_overflow_dlq.jsonl` so operators
        can replay them later. Non-blocking (sync write) — acceptable because this
        is the last-resort path after all queues/buffers are exhausted.
        """
        try:
            payload = {
                "topic": getattr(event, "topic", "unknown"),
                "data": getattr(event, "data", {}),
                "ingest_ts_ns": getattr(event, "ingest_ts_ns", 0),
                "lost_at_ns": timebase.now_ns(),
            }
            dlq_path = os.path.join(os.getenv("HFT_STATE_DIR", ".state"), "exec_overflow_dlq.jsonl")
            os.makedirs(os.path.dirname(dlq_path), exist_ok=True)
            with open(dlq_path, "ab") as f:
                f.write(jsonfast.dumps(payload) + b"\n")
        except Exception as exc:
            logger.error("exec_overflow_dlq_write_failed", error=str(exc))

    def _safe_enqueue_exec(self, event) -> None:
        """Enqueue exec event with overflow buffer fallback."""
        from hft_platform.observability.metrics import MetricsRegistry

        try:
            self.raw_exec_queue.put_nowait(event)
        except asyncio.QueueFull:
            buf_len = len(self._exec_overflow_buf)
            if buf_len >= self._EXEC_OVERFLOW_MAX:
                self._exec_overflow_evicted += 1
                MetricsRegistry.get().exec_overflow_evicted_total.inc()
                logger.critical(
                    "exec_overflow_buf FULL — fill persisted to DLQ file",
                    evicted_count=self._exec_overflow_evicted,
                    event_topic=getattr(event, "topic", "?"),
                )
                self._persist_lost_exec_event(event)
                self.storm_guard.trigger_halt("exec_overflow_buf_exhausted")
                return
            self._exec_overflow_buf.append(event)
            self._exec_overflow_counter += 1
            MetricsRegistry.get().exec_queue_overflow_total.inc()
            logger.critical(
                "raw_exec_queue FULL — fill routed to overflow buffer",
                overflow_count=self._exec_overflow_counter,
                buf_depth=buf_len + 1,
            )
            if self._exec_overflow_counter >= 3:
                self.storm_guard.trigger_halt("exec_queue_overflow_repeated")

    def _on_exec(self, topic, data):
        # This callback runs in Shioaji thread.
        # We must schedule work on the main loop.
        loop = getattr(self, "loop", None)
        from hft_platform.execution.normalizer import RawExecEvent

        # For deal AND order callbacks, resolve strategy_id as early as possible.
        # Prefer strong correlation (broker IDs/custom_field token in order_id_map),
        # then fall back to the pending fill index only when necessary.
        #
        # This used to read ``topic == "deal"``, which is why hft.orders held
        # 414 rows at 100% strategy_id='UNKNOWN' while fills were 9/9 correctly
        # attributed: the order topic never entered this block at all. The
        # order-ACK callback cannot resolve by broker id either, because it
        # arrives ~4.3 ms BEFORE place_order() returns the Trade that carries
        # those ids, so order_id_map cannot contain them yet:
        #
        #   13:55:19.204785  order callback, map_size=1 -> UNKNOWN
        #   13:55:19.209064  _register_broker_ids writes ordno  (4.3 ms late)
        #
        # The pending-fill index, by contrast, is registered BEFORE dispatch
        # (``_register_pending_fill``), so it is already populated when the ACK
        # lands. The order path must PEEK it rather than consume it -- the fill
        # that follows is the rightful consumer.
        if topic in ("deal", "order") and hasattr(self, "order_adapter") and self.order_adapter is not None:
            _payload = data.get("payload", data) if isinstance(data, dict) else data
            if isinstance(_payload, dict):
                _get = _payload.get
                _order = _payload.get("order")
                _full_code = _payload.get("full_code")
                _code = _payload.get("code")
                _action = _payload.get("action")
                _id_candidates = [
                    _payload.get("ordno"),
                    _payload.get("ord_no"),
                    _payload.get("seqno"),
                    _payload.get("seq_no"),
                    _payload.get("order_id"),
                    _payload.get("id"),
                    _payload.get("custom_field"),
                ]
                if isinstance(_order, dict):
                    _id_candidates.extend(
                        [
                            _order.get("ordno"),
                            _order.get("ord_no"),
                            _order.get("seqno"),
                            _order.get("seq_no"),
                            _order.get("order_id"),
                            _order.get("id"),
                            _order.get("custom_field"),
                        ]
                    )
            else:
                _full_code = getattr(_payload, "full_code", None)
                _code = getattr(_payload, "code", None)
                _action = getattr(_payload, "action", None)
                _order = getattr(_payload, "order", None)
                _id_candidates = [
                    getattr(_payload, "ordno", None),
                    getattr(_payload, "ord_no", None),
                    getattr(_payload, "seqno", None),
                    getattr(_payload, "seq_no", None),
                    getattr(_payload, "order_id", None),
                    getattr(_payload, "id", None),
                    getattr(_payload, "custom_field", None),
                ]
                if _order is not None:
                    _id_candidates.extend(
                        [
                            getattr(_order, "ordno", None),
                            getattr(_order, "ord_no", None),
                            getattr(_order, "seqno", None),
                            getattr(_order, "seq_no", None),
                            getattr(_order, "order_id", None),
                            getattr(_order, "id", None),
                            getattr(_order, "custom_field", None),
                        ]
                    )
            # The order topic nests what the deal topic carries flat. shioaji
            # delivers {"contract": {...}, "order": {...}, "status": {...}} on
            # `order`, so `action` lives on `order` and the symbol on
            # `contract` -- exactly how normalize_order reads them
            # (execution/normalizer.py:257,273). The id candidates above
            # already descend into `order`; `action` and the symbol did not,
            # so on every real order callback `_action` was None and both
            # attribution branches below were skipped in silence.
            if _action is None:
                _action = _payload_field(_order, "action")
            if _full_code is None and _code is None:
                _contract = _payload_field(_payload, "contract")
                _full_code = _payload_field(_contract, "full_code")
                _code = _payload_field(_contract, "code")

            _resolved = None
            # ordno never repeats; the other ids are recycled by the broker and
            # count only while their order is live (see OrderIdResolver.is_live).
            _strong_ids = [
                str(v)
                for src in (_payload, _order)
                for v in (_payload_field(src, "ordno"), _payload_field(src, "ord_no"))
                if v
            ]
            _ids = _strong_ids + [str(v) for v in _id_candidates if v and str(v) not in _strong_ids]
            resolver = getattr(self.order_adapter, "order_id_resolver", None)
            # No candidates means nothing to look up. This runs on the broker
            # callback thread, so an empty-list resolver call is pure overhead
            # on every callback that carries no ids.
            if resolver is not None and _ids:
                _resolved = resolver.resolve_strategy_id_from_candidates(_ids, strong=len(_strong_ids))
                if _resolved == "UNKNOWN":
                    _resolved = None
            if _resolved is None and _action:
                _symbols = [str(v) for v in (_full_code, _code) if v]
                if _symbols:
                    if topic == "deal":
                        _resolved = self.order_adapter.resolve_strategy_from_deal_candidates(_symbols, str(_action))
                    else:
                        _resolved = self.order_adapter.peek_strategy_from_pending_candidates(_symbols, str(_action))
            if _resolved and isinstance(data, dict):
                data["_resolved_strategy_id"] = _resolved
            if topic == "order" and _action and isinstance(data, dict) and not data.get("_resolved_order_key"):
                # Backfills hft.orders.client_order_id, which the resolver
                # cannot supply on an ACK: it keys off broker ids that
                # _register_broker_ids has not written yet. Without it the
                # column is empty and hft.orders cannot be joined to hft.fills.
                _symbols_ok = [str(v) for v in (_full_code, _code) if v]
                if _symbols_ok:
                    _order_key = self.order_adapter.peek_order_key_from_pending_candidates(_symbols_ok, str(_action))
                    if _order_key:
                        data["_resolved_order_key"] = _order_key

        event = RawExecEvent(topic, data, timebase.now_ns())
        if not self.running:
            # Buffer for later drain instead of dropping — broker can send callbacks
            # before run() sets self.running = True.
            if len(self._exec_overflow_buf) < self._EXEC_OVERFLOW_MAX:
                self._exec_overflow_buf.append(event)
            else:
                self._exec_overflow_evicted += 1
                logger.critical(
                    "exec_overflow_buf_full_pre_start — fill persisted to DLQ file",
                    evicted_count=self._exec_overflow_evicted,
                    event_topic=topic,
                )
                self._persist_lost_exec_event(event)
                self._exec_startup_overflow_lost = True
            return
        if loop is not None:
            try:
                loop.call_soon_threadsafe(self._safe_enqueue_exec, event)
            except RuntimeError:
                # Loop is closing/closed — fall through to overflow buffer
                if len(self._exec_overflow_buf) < self._EXEC_OVERFLOW_MAX:
                    self._exec_overflow_buf.append(event)
                else:
                    self._exec_overflow_evicted += 1
                    self._persist_lost_exec_event(event)
                    logger.critical(
                        "exec_overflow_buf FULL during loop shutdown — fill persisted to DLQ",
                        evicted_count=self._exec_overflow_evicted,
                    )
        else:
            # I-H4: loop not yet assigned (startup race) — buffer so events aren't dropped
            if len(self._exec_overflow_buf) >= self._EXEC_OVERFLOW_MAX:
                self._exec_overflow_evicted += 1
                try:
                    from hft_platform.observability.metrics import MetricsRegistry

                    MetricsRegistry.get().exec_overflow_evicted_total.inc()
                except Exception:
                    pass  # metrics may not be ready during early startup
                logger.critical(
                    "exec_overflow_buf FULL in broker thread — fill persisted to DLQ file",
                    evicted_count=self._exec_overflow_evicted,
                    event_topic=getattr(event, "topic", "?"),
                )
                self._persist_lost_exec_event(event)
                # Flag for deferred halt — checked when loop becomes available
                self._exec_startup_overflow_lost = True
                return
            self._exec_overflow_buf.append(event)

    async def _recorder_bridge(self):
        """Bridge all Bus events to Recorder."""
        # Safety guard: if all direct recording flags are set, this coroutine should not run.
        if self._md_record_direct and self._fill_record_direct and self._order_record_direct:
            logger.info(
                "recorder_bridge_early_exit",
                reason="all_direct_recording_enabled",
            )
            return
        # Start from the beginning to capture the first event
        batch_size = int(os.getenv("HFT_BUS_BATCH_SIZE", "0") or "0")
        consumer = (
            self.bus.consume_batch(
                batch_size, start_cursor=_RECORDER_BRIDGE_START_CURSOR, consumer_name="recorder_bridge"
            )
            if batch_size > 1
            else self.bus.consume(start_cursor=_RECORDER_BRIDGE_START_CURSOR, consumer_name="recorder_bridge")
        )
        from hft_platform.contracts.execution import FillEvent, OrderEvent
        from hft_platform.events import BidAskEvent, TickEvent
        from hft_platform.observability.metrics import MetricsRegistry
        from hft_platform.recorder.mapper import map_event_to_record

        metadata = self.symbol_metadata
        price_codec = PriceCodec(self.price_scale_provider)
        try:
            async for item in consumer:
                batch = item if isinstance(item, list) else [item]
                for event in batch:
                    if self._md_record_direct and isinstance(event, (TickEvent, BidAskEvent)):
                        continue
                    # Skip FillEvent/OrderEvent if direct recording is enabled (avoid duplicates)
                    if self._fill_record_direct and isinstance(event, FillEvent):
                        continue
                    if self._order_record_direct and isinstance(event, OrderEvent):
                        continue
                    if isinstance(event, TickEvent) and not self._recorder_seen_tick:
                        self._recorder_seen_tick = True
                        logger.info("Recorder saw Tick event", symbol=event.symbol)
                    elif isinstance(event, BidAskEvent) and not self._recorder_seen_bidask:
                        self._recorder_seen_bidask = True
                        logger.info("Recorder saw BidAsk event", symbol=event.symbol, snapshot=event.is_snapshot)
                    mapped = map_event_to_record(event, metadata, price_codec)
                    if not mapped:
                        continue
                    topic, payload = mapped
                    if self._recorder_drop_on_full:
                        try:
                            self.recorder_queue.put_nowait({"topic": topic, "data": payload})
                        except asyncio.QueueFull:
                            self._recorder_bridge_drops += 1
                            MetricsRegistry.get().recorder_bridge_drops_total.labels(topic=topic).inc()
                            if self._recorder_bridge_drops % 100 == 1:
                                logger.warning(
                                    "recorder_bridge_queue_full",
                                    topic=topic,
                                    drops=self._recorder_bridge_drops,
                                )
                    else:
                        await self.recorder_queue.put({"topic": topic, "data": payload})
        except asyncio.CancelledError:
            pass
