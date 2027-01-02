"""In-process detection of critical faults, designed for a P99 of at most 100 ms.

One daemon thread checks a fixed set of probes every ``CHECK_INTERVAL_S``. Each
probe reads a signal the platform already keeps, such as a task's done flag, the
StormGuard state or a journal's failure reason. The detector only observes: it
counts, sets gauges, logs and writes a ``critical_fault`` trace record. It never
places, cancels or blocks an order, changes StormGuard or restarts anything.

A state-based fault is seen by the next check, so its delay is at most one check
interval plus the time the thread waits for the GIL. Event-loop stalls are
measured with a ping: the detector schedules one callback on the loop and
expects it back within ``LOOP_STALL_S``. At most one ping is outstanding, so a
stalled loop does not build a backlog.

Limits:

* A call that holds the GIL stops every Python thread, this one included. Such a
  pause is reported when the GIL is released, not while it lasts. The detector
  sees it as its own missed checks. ``HFT_FAULT_WATCHER_ENABLED=1`` adds a process
  that reads this thread's heartbeat and reports the pause while it lasts, in the
  evidence file and on stderr. The counters still move only once the GIL is free.
* Silence is not a fault until it has lasted a while. For the feed the honest
  quantity is the delay after the silence threshold is crossed. The time since
  the last tick is not a detection delay.
* A broker session that dies without an SDK notification, a failed login flag or
  a failed order is not visible in process at all.
* A critical thread is watched by name only once it has been seen. The hot path's
  kernel, risk publisher and command consumer are watched through the threads their
  current stack holds, so one that died before the detector started is reported.

Counters are read from zero, not from their value when the detector starts, so a
loss that happened during startup is reported at the first check. Each detection
is also appended to a dated file under ``HFT_FAULT_EVIDENCE_DIR``, so a restart
does not erase the record that it happened.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from structlog import get_logger

from hft_platform.contracts.strategy import StormGuardState
from hft_platform.diagnostics import trace as trace_module
from hft_platform.observability.metric_write import metric_write
from hft_platform.observability.metrics import (
    CRITICAL_FAULTS,
    EXEC_RECORDER_FALLBACK_TOPICS,
    MetricsRegistry,
)
from hft_platform.observability.stall_watcher import StallWatcher

logger = get_logger("observability.fault_detector")

_TZ_TAIPEI = ZoneInfo("Asia/Taipei")
CHECK_INTERVAL_S = 0.02
LOOP_STALL_S = 0.05
DEFAULT_EVIDENCE_DIR = "outputs/fault_detections"
EVIDENCE_MAX_BYTES = 10_000_000
WATCHER_CHECK_EVERY = 50
UNTRACED_FAULTS = frozenset({"trace_writer_failure"})
TRACE_WRITE_BLOCKED_S = 1.0
ORDER_SESSION_ERRORS = 3
HALT_STOPPED_TASKS = frozenset({"order", "exec_gateway"})
UNSUPERVISED_TASKS = ("checkpoint_writer", "rejection_consumer")
CRITICAL_THREADS = frozenset(
    {
        "loop-stall-watchdog",
        "decision-trace-writer",
        "ledger-journal-writer",
        "hotpath-assembly",
        "hotpath-journal-drainer",
        "wal-batch-timer",
        "shioaji-quote-dispatch",
        "shioaji-quote-dispatch-deque",
    }
)

Subjects = Mapping[str, float | None]
Probe = Callable[[], Subjects]
NO_FAULT: Subjects = {}


@dataclass(frozen=True, slots=True)
class FaultDetection:
    """One newly seen fault. ``bound_s`` is the longest time it can have gone unnoticed."""

    fault: str
    subject: str
    detected_at: float
    bound_s: float


class LoopStallProbe:
    """Ask the loop to run one callback and time the answer.

    A pause that stopped this thread too can begin and end between two pings. The
    probe then finds that it was not called for ``stall_s``. That alone only says
    this thread ran late, so it is reported when the loop's own heartbeat shows a
    gap of ``stall_s`` over the same stretch.
    """

    __slots__ = (
        "_loop",
        "_stall_s",
        "_clock",
        "_sent_at",
        "_answered_at",
        "_alive_at",
        "_waiting",
        "_called_at",
        "_beat_at",
        "_late_beat_at",
    )

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        stall_s: float = LOOP_STALL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._loop = loop
        self._stall_s = stall_s
        self._clock = clock
        self._sent_at = self._answered_at = self._alive_at = clock()
        self._waiting = False
        self._called_at: float | None = None
        self._beat_at: float | None = None
        self._late_beat_at: float | None = None

    def _answer(self) -> None:
        self._answered_at = self._clock()
        self._waiting = False
        if self._beat_at is None:
            self._beat()

    def _beat(self) -> None:
        """Runs on the loop every half ``stall_s`` and remembers when it last came late."""
        now = self._clock()
        if self._beat_at is not None and now - self._beat_at >= self._stall_s:
            self._late_beat_at = now
        self._beat_at = now
        self._loop.call_later(self._stall_s / 2, self._beat)

    def _loop_paused_since(self, since: float, now: float) -> bool:
        if self._beat_at is None or now - self._beat_at >= self._stall_s:
            return True
        return self._late_beat_at is not None and self._late_beat_at > since

    def due_in(self) -> float | None:
        """Seconds until an unanswered ping counts as a stall; None when there is nothing to wait for."""
        if not self._waiting:
            return None
        remaining = self._sent_at + self._stall_s - self._clock()
        return remaining if remaining > 0 else None

    def stalled_for(self) -> float:
        """Seconds since the loop last answered while a ping is overdue, else 0."""
        now = self._clock()
        return now - self._alive_at if self._waiting and now - self._sent_at >= self._stall_s else 0.0

    def __call__(self) -> Subjects:
        now, called_at = self._clock(), self._called_at
        self._called_at = now
        stalled = self._check_ping()
        if called_at is not None and now - called_at >= self._stall_s and self._loop_paused_since(called_at, now):
            return {"all_python_threads": called_at, **stalled}
        return stalled

    def _check_ping(self) -> Subjects:
        if self._waiting:
            return {"loop": self._alive_at} if self._clock() - self._sent_at >= self._stall_s else NO_FAULT
        previous_alive = self._alive_at
        stalled = self._answered_at - self._sent_at >= self._stall_s
        self._alive_at = self._answered_at
        self._sent_at = self._clock()
        self._waiting = True
        try:
            self._loop.call_soon_threadsafe(self._answer)
        except RuntimeError:
            return {"loop_closed": previous_alive}
        return {"loop": previous_alive} if stalled else NO_FAULT


class IncreaseProbe:
    """Report each increase of a counter once, under a subject that names the new total.

    Counting starts from zero, so a total that grew before the first check is
    reported by that check. The counters read here are process-local and start
    at zero with the process.
    """

    __slots__ = ("_read", "_last")

    def __init__(self, read: Callable[[], Mapping[str, float]]) -> None:
        self._read = read
        self._last: dict[str, float] = {}

    def __call__(self) -> Subjects:
        current = self._read()
        grown = {f"{name}:{int(total)}": None for name, total in current.items() if total > self._last.get(name, 0)}
        self._last = dict(current)
        return grown


class EvidenceLog:
    """Append each detection to ``<directory>/<YYYYMMDD>.jsonl`` (Taipei date) on the detector thread.

    Counters, gauges and the active set live in the process and are gone after a
    restart; this file is not. A failed or refused write is counted in ``lost`` and
    logged once until a write succeeds again; it never stops the detector. A day's
    file stops growing at ``max_bytes``.
    """

    __slots__ = ("_directory", "_max_bytes", "_failing", "lost", "written")

    def __init__(self, directory: str | os.PathLike[str], max_bytes: int = EVIDENCE_MAX_BYTES) -> None:
        self._directory = Path(directory)
        self._max_bytes = max(1, max_bytes)
        self._failing = False
        self.lost = 0
        self.written = 0

    @property
    def directory(self) -> Path:
        return self._directory

    def write(self, detection: FaultDetection, bound_ms: float) -> None:
        record = {
            "wall_ns": time.time_ns(),
            "fault": detection.fault,
            "subject": detection.subject,
            "bound_ms": bound_ms,
            "pid": os.getpid(),
        }
        line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8", "backslashreplace")
        path = self._directory / f"{datetime.now(tz=_TZ_TAIPEI):%Y%m%d}.jsonl"
        try:
            self._directory.mkdir(parents=True, exist_ok=True)
            if (path.stat().st_size if path.exists() else 0) + len(line) > self._max_bytes:
                raise OSError("fault evidence file is full")
            with path.open("ab", buffering=0) as stream:
                if stream.write(line) != len(line):
                    raise OSError("short fault evidence write")
        except OSError as exc:
            self.lost += 1
            if not self._failing:
                self._failing = True
                logger.error("critical_fault_evidence_write_failed", path=str(path), error=str(exc))
            return
        self.written += 1
        if self._failing:
            self._failing = False
            logger.info("critical_fault_evidence_write_recovered", lost=self.lost)


class CriticalFaultDetector:
    """Run the probes on one thread and report each fault when it first appears."""

    def __init__(
        self,
        probes: Mapping[str, Probe],
        *,
        interval_s: float = CHECK_INTERVAL_S,
        clock: Callable[[], float] = time.monotonic,
        on_fault: Callable[[FaultDetection], None] | None = None,
        evidence: EvidenceLog | None = None,
        watcher: StallWatcher | None = None,
    ) -> None:
        unknown = set(probes) - set(CRITICAL_FAULTS)
        if unknown:
            raise ValueError(f"undeclared critical faults: {sorted(unknown)}")
        self._probes = dict(probes)
        self._interval_s = max(0.001, interval_s)
        self._clock = clock
        self._on_fault = on_fault
        self._evidence = evidence
        self.watcher = watcher
        self._watcher_checks = 0
        self._active: dict[str, dict[str, float]] = {fault: {} for fault in self._probes}
        self._last_ok = dict.fromkeys(self._probes, clock())
        self._last_check = clock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._sequence = 0
        self._failing: set[str] = set()
        self._stall_shown = False
        self._metrics = MetricsRegistry.get()

    def active(self, fault: str) -> tuple[str, ...]:
        return tuple(self._active[fault])

    def start(self) -> None:
        if self._thread is not None:
            return
        self._last_check = self._clock()
        self._last_ok = dict.fromkeys(self._probes, self._last_check)
        self._stop.clear()
        if self.watcher is not None:
            try:
                self.watcher.start()
            except Exception as exc:
                logger.error("stall_watcher_unavailable", error_type=type(exc).__name__, error=str(exc))
                self.watcher = None
        self._thread = threading.Thread(target=self._run, name="critical-fault-detector", daemon=True)
        self._thread.start()
        with metric_write:
            self._metrics.critical_fault_detector_running.set(1)
        logger.info("critical_fault_detector_started", interval_s=self._interval_s, faults=sorted(self._probes))

    def stop(self) -> None:
        """Stop before an intended shutdown, so that stopping tasks are not reported as dead."""
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=1.0)
            if self.watcher is not None:
                self.watcher.stop()
            with metric_write:
                self._metrics.critical_fault_detector_running.set(0)

    def _run(self) -> None:
        while not self._stop.is_set():
            wait_s = self._interval_s
            try:
                self.check_once()
                wait_s = self._next_wait()
            except Exception as exc:
                logger.error("critical_fault_check_failed", error_type=type(exc).__name__)
            self._stop.wait(wait_s)

    def _publish_stall_age(self) -> None:
        """Show a stall while it lasts; the metrics thread still answers when only the loop is blocked."""
        probe = self._probes.get("event_loop_stall")
        age = probe.stalled_for() if isinstance(probe, LoopStallProbe) else 0.0
        if age or self._stall_shown:
            self._stall_shown = age > 0
            with metric_write:
                self._metrics.event_loop_stalled_seconds.set(age)

    def _next_wait(self) -> float:
        stall_probe = self._probes.get("event_loop_stall")
        due = stall_probe.due_in() if isinstance(stall_probe, LoopStallProbe) else None
        return self._interval_s if due is None else min(self._interval_s, due)

    def check_once(self) -> list[FaultDetection]:
        """Check every fault. Counters and gauges move first; slower logging follows once all probes ran."""
        started = self._clock()
        self._beat()
        with metric_write:
            self._metrics.critical_fault_check_gap_ms.observe((started - self._last_check) * 1000.0)
        self._last_check = started
        fresh: list[FaultDetection] = []
        for fault, probe in self._probes.items():
            probe_started = self._clock()
            try:
                subjects = probe()
            except Exception as exc:
                with metric_write:
                    self._metrics.critical_fault_probe_errors_total.labels(fault=fault).inc()
                if fault not in self._failing:
                    self._failing.add(fault)
                    logger.error("critical_fault_probe_failed", fault=fault, error_type=type(exc).__name__)
                continue
            self._failing.discard(fault)
            known = self._active[fault]
            if subjects or known:
                fresh.extend(self._update(fault, subjects, known))
            self._last_ok[fault] = probe_started
        self._publish_stall_age()
        for detection in fresh:
            self._publish(detection)
            self._beat()
        return fresh

    def _beat(self) -> None:
        """Tell the watcher process that Python threads run, and notice now and then if it is gone."""
        if self.watcher is None or self._stop.is_set():
            return
        self.watcher.beat()
        self._watcher_checks += 1
        if self._watcher_checks % WATCHER_CHECK_EVERY == 0:
            self.watcher.check()

    def _update(self, fault: str, subjects: Subjects, known: dict[str, float]) -> list[FaultDetection]:
        now = self._clock()
        fresh = []
        for subject, absent_at in subjects.items():
            if subject in known:
                continue
            known[subject] = now
            bound_s = max(0.0, now - (self._last_ok[fault] if absent_at is None else absent_at))
            detection = FaultDetection(fault, subject, now, bound_s)
            fresh.append(detection)
            with metric_write:
                self._metrics.critical_fault_detected_total.labels(fault=fault).inc()
            with metric_write:
                self._metrics.critical_fault_detection_bound_ms.labels(fault=fault).observe(bound_s * 1000.0)
            if self._on_fault is not None:
                self._on_fault(detection)
        for subject in [subject for subject in known if subject not in subjects]:
            lasted_s = now - known.pop(subject)
            logger.info("critical_fault_cleared", fault=fault, subject=subject, lasted_s=round(lasted_s, 3))
        with metric_write:
            self._metrics.critical_fault_active.labels(fault=fault).set(1 if known else 0)
        return fresh

    def _publish(self, detection: FaultDetection) -> None:
        """Trace, log and keep evidence of one detection.

        A fault in ``UNTRACED_FAULTS`` is about the trace itself: a record of it would be
        refused, counted as one more loss and detected again on the next check.
        """
        bound_ms = round(detection.bound_s * 1000.0, 3)
        sampler = trace_module.current_trace_sampler()
        if sampler is not None and detection.fault not in UNTRACED_FAULTS:
            self._sequence += 1
            sampler.emit_always(
                stage="critical_fault",
                trace_id=f"fault:{detection.fault}:{time.time_ns()}:{self._sequence}",
                payload={"fault": detection.fault, "subject": detection.subject, "bound_ms": bound_ms},
            )
        report = logger.warning if detection.fault == "event_loop_stall" else logger.critical
        report("critical_fault_detected", fault=detection.fault, subject=detection.subject, bound_ms=bound_ms)
        if self._evidence is not None:
            self._evidence.write(detection, bound_ms)


def task_probe(system: Any) -> Probe:
    """Tasks that ended while the system runs. A clean end of a HALT-stopped task is normal control flow."""
    supervised = tuple(name for name, _, _ in system._iter_supervised_services())

    def check() -> Subjects:
        if not system.running:
            return NO_FAULT
        dead: dict[str, float | None] = {}
        for name in supervised + UNSUPERVISED_TASKS:
            task = system.tasks.get(name)
            if task is None or not task.done():
                continue
            clean = not task.cancelled() and task.exception() is None
            if clean and (name in HALT_STOPPED_TASKS or name in UNSUPERVISED_TASKS):
                continue
            dead[name] = None
        return dead

    return check


def thread_probe(names: frozenset[str] = CRITICAL_THREADS) -> Probe:
    """Threads of a critical name that are fewer than they were. A replacement thread clears the fault."""
    expected: Counter[str] = Counter()

    def check() -> Subjects:
        alive = Counter(thread.name for thread in threading.enumerate() if thread.name in names)
        for name, count in alive.items():
            if count > expected[name]:
                expected[name] = count
        return {name: None for name, count in expected.items() if alive[name] < count}

    return check


HOTPATH_LOOPS = (("engine", "kernel"), ("publisher", "risk_publisher"), ("consumer", "command_consumer"))


def hotpath_probe(assembly: Any) -> Probe:
    """Hot path loops of the current stack whose thread was started and has ended.

    A stack being torn down is detached from the assembly before its threads stop,
    so an intended stop is never seen here. A thread not started yet holds no
    reference and is not a fault.
    """

    def check() -> Subjects:
        stack = getattr(assembly, "stack", None)
        if stack is None:
            return NO_FAULT
        dead: dict[str, float | None] = {}
        for attribute, subject in HOTPATH_LOOPS:
            thread = getattr(getattr(stack, attribute, None), "_thread", None)
            if isinstance(thread, threading.Thread) and not thread.is_alive():
                dead[f"hotpath_{subject}"] = None
        if dead and getattr(assembly, "stack", None) is not stack:
            return NO_FAULT
        return dead

    return check


def merged_probe(*probes: Probe) -> Probe:
    def check() -> Subjects:
        found: dict[str, float | None] = {}
        for probe in probes:
            found.update(probe())
        return found

    return check


def halt_probe(storm_guard: Any) -> Probe:
    def check() -> Subjects:
        return {"halt": None} if storm_guard.state == StormGuardState.HALT else NO_FAULT

    return check


def feed_probe(
    md_service: Any, storm_guard: Any, market_open: Callable[[], bool], clock: Callable[[], float] = time.monotonic
) -> Probe:
    """No event from any symbol for StormGuard's feed-gap threshold, counted from the open at the earliest."""
    open_since: float | None = None

    def check() -> Subjects:
        nonlocal open_since
        if not market_open() or not storm_guard._session_active:
            open_since = None
            return NO_FAULT
        now = clock()
        if open_since is None:
            open_since = now
        crossed_at = max(open_since, md_service.last_event_mono) + storm_guard.thresholds.feed_gap_storm_s
        return {"all_symbols": crossed_at} if now >= crossed_at else NO_FAULT

    return check


def session_probe(clients: Mapping[str, Any], order_adapter: Any, session_down: Callable[[], float]) -> Probe:
    """Logins that went away after they were up, orders that keep failing on the session, and SDK notices."""
    was_up: set[str] = set()
    notices = IncreaseProbe(lambda: {"sdk_session_down": session_down()})
    threshold = max(1, int(os.getenv("HFT_ORDER_SESSION_DOWN_THRESHOLD", str(ORDER_SESSION_ERRORS))))

    def check() -> Subjects:
        lost = dict(notices())
        for name, client in clients.items():
            if getattr(client, "logged_in", None) is True:
                was_up.add(name)
            elif name in was_up:
                lost[f"{name}_logged_out"] = None
        errors = getattr(order_adapter, "consecutive_session_errors", 0)
        if isinstance(errors, int) and errors >= threshold:
            lost["order_session_errors"] = None
        return lost

    return check


def journal_probe(system: Any) -> Probe:
    def check() -> Subjects:
        failed: dict[str, float | None] = {}
        admission = getattr(getattr(system, "risk_engine", None), "admission", None)
        writer = getattr(getattr(admission, "durable_journal", None), "_writer", None)
        reason = getattr(writer, "failed", None)
        if isinstance(reason, str):
            failed[f"admission:{reason}"] = None
        journal = getattr(getattr(system, "hotpath_assembly", None), "journal", None)
        if isinstance(getattr(journal, "drainer_error", None), BaseException):
            failed["hotpath:drainer"] = None
        if getattr(journal, "_was_full", None) is True:
            failed["hotpath:full"] = None
        return failed

    return check


def wal_probe(recorder: Any, metrics: MetricsRegistry) -> Probe:
    """Failed execution fallbacks, fills without a WAL, a failing batch writer and recorder data loss."""
    failures = {
        topic: metrics.recorder_exec_wal_fallback_failure_total.labels(topic=topic)
        for topic in EXEC_RECORDER_FALLBACK_TOPICS
    }
    counted = IncreaseProbe(
        lambda: {topic: child._value.get() for topic, child in failures.items()}
        | {"fill_data_loss": metrics.exec_fill_data_loss_total._value.get()}
    )

    def check() -> Subjects:
        failed = dict(counted())
        batches = (
            getattr(getattr(recorder, "_wal_first_writer", None), "_wal", None),
            getattr(getattr(recorder, "writer", None), "_wal_batch_writer", None),
        )
        if any(getattr(batch, "_write_failing", None) is True for batch in batches):
            failed["wal_batch_write"] = None
        state = getattr(getattr(recorder, "health_tracker", None), "state", None)
        if getattr(state, "name", None) == "DATA_LOSS":
            failed["recorder_data_loss"] = None
        return failed

    return check


def trace_probe() -> Probe:
    lost = IncreaseProbe(_critical_trace_losses)

    def check() -> Subjects:
        failed = dict(lost())
        sampler = trace_module.current_trace_sampler()
        if sampler is None:
            return failed
        if sampler.write_failing:
            failed["write_failing"] = None
        blocked_s = sampler.write_blocked_s()
        if blocked_s >= TRACE_WRITE_BLOCKED_S:
            failed["write_blocked"] = time.monotonic() - blocked_s + TRACE_WRITE_BLOCKED_S
        return failed

    return check


def _critical_trace_losses() -> Mapping[str, float]:
    """Critical records this process lost, and earlier processes that ended without draining their trace."""
    sampler = trace_module.current_trace_sampler()
    return {
        "records_lost": sampler.critical_lost_total if sampler is not None else 0,
        "unclean_shutdown": MetricsRegistry.get().trace_unclean_shutdowns_total._value.get(),
    }


def _env_seconds(name: str, default: float) -> float:
    """Read a duration given in milliseconds; an unusable value keeps the default."""
    try:
        value = float(os.getenv(name, ""))
    except ValueError:
        return default
    return value / 1000.0 if 1.0 <= value <= 60_000.0 else default


def evidence_log_from_env() -> EvidenceLog | None:
    """``HFT_FAULT_EVIDENCE_DIR``; empty, ``0`` or ``off`` keeps detections in memory, logs and trace only."""
    directory = os.getenv("HFT_FAULT_EVIDENCE_DIR", DEFAULT_EVIDENCE_DIR).strip()
    if directory.lower() in {"", "0", "false", "no", "off"}:
        return None
    return EvidenceLog(directory)


def stall_watcher_from_env(stall_s: float) -> StallWatcher | None:
    """``HFT_FAULT_WATCHER_ENABLED``; off unless set. It shares the evidence directory and the stall limit."""
    if os.getenv("HFT_FAULT_WATCHER_ENABLED", "0").strip().lower() not in {"1", "true", "yes", "on"}:
        return None
    evidence = evidence_log_from_env()
    return StallWatcher(stall_s, None if evidence is None else evidence.directory, EVIDENCE_MAX_BYTES)


def build_fault_detector(
    system: Any, loop: asyncio.AbstractEventLoop, on_fault: Callable[[FaultDetection], None] | None = None
) -> CriticalFaultDetector | None:
    """Bind every probe to the running system; None when ``HFT_FAULT_DETECT_ENABLED`` turns it off."""
    if os.getenv("HFT_FAULT_DETECT_ENABLED", "1").strip().lower() in {"0", "false", "no", "off"}:
        return None
    metrics = MetricsRegistry.get()
    clients = {"quote": system.md_client}
    if getattr(system, "order_mode", "sim") != "disabled":
        clients["order"] = system.order_client
    trading_hours = metrics.market_trading_hours_active
    stall_s = _env_seconds("HFT_FAULT_LOOP_STALL_MS", LOOP_STALL_S)
    session_down = metrics.shioaji_session_down_total
    return CriticalFaultDetector(
        {
            "event_loop_stall": LoopStallProbe(loop, stall_s),
            "critical_task_dead": task_probe(system),
            "critical_thread_dead": merged_probe(
                thread_probe(), hotpath_probe(getattr(system, "hotpath_assembly", None))
            ),
            "stormguard_halt": halt_probe(system.storm_guard),
            "feed_silence": feed_probe(system.md_service, system.storm_guard, lambda: trading_hours._value.get() == 1),
            "broker_session_loss": session_probe(clients, system.order_adapter, session_down._value.get),
            "journal_failure": journal_probe(system),
            "wal_fallback_failure": wal_probe(system.recorder, metrics),
            "trace_writer_failure": trace_probe(),
        },
        interval_s=_env_seconds("HFT_FAULT_CHECK_INTERVAL_MS", CHECK_INTERVAL_S),
        on_fault=on_fault,
        evidence=evidence_log_from_env(),
        watcher=stall_watcher_from_env(stall_s),
    )
